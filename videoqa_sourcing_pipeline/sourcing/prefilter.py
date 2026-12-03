"""Offline ffprobe/ffmpeg hard pre-filter integrated with SQLite registry writeback."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
from pathlib import Path
from typing import Any

from sourcing.config import load_redlines
from sourcing.db import SourcingDB


def _find_bin(name: str, env_var: str) -> str | None:
    override = os.environ.get(env_var)
    if override and os.path.exists(override):
        return override
    return shutil.which(name)


def _clean_sub_text(raw: str) -> str:
    lines = []
    for line in raw.splitlines():
        s = line.strip()
        if not s or "-->" in s or re.match(r"^\d+$", s):
            continue
        if s.upper().startswith(("WEBVTT", "KIND:", "LANGUAGE:", "NOTE")):
            continue
        s = re.sub(r"<[^>]+>", " ", s)
        s = re.sub(r"\{[^}]+\}", " ", s)
        lines.append(s)
    return " ".join(lines)


def _scan(text: str, terms: list[str]) -> list[str]:
    low = (text or "").lower()
    return [t for t in terms if t in low]


def _parse_fps(rate_str: Any) -> float | None:
    s = str(rate_str or "").strip()
    if not s or s in ("0/0", "0"):
        return None
    if "/" in s:
        num, den = s.split("/", 1)
        try:
            d = float(den)
            return float(num) / d if d > 0 else None
        except ValueError:
            return None
    try:
        v = float(s)
        return v if v > 0 else None
    except ValueError:
        return None


def analyze_local_video(
    video_path: Path,
    sub_path: Path | None = None,
    visual_check: bool = False,
    require_en_sub: bool = False,
    redlines: dict[str, Any] | None = None,
) -> dict[str, Any]:
    rl = redlines or load_redlines()
    ffprobe = _find_bin("ffprobe", "VIDEOQA_FFPROBE")
    ffmpeg = _find_bin("ffmpeg", "VIDEOQA_FFMPEG")
    if not ffprobe:
        raise RuntimeError("ffprobe not found in PATH or VIDEOQA_FFPROBE.")

    proc = subprocess.run(
        [ffprobe, "-v", "error", "-print_format", "json", "-show_format", "-show_streams", str(video_path)],
        capture_output=True, text=True, check=False,
    )
    if proc.returncode != 0:
        return {"decision": "REJECT", "reasons": [f"FFPROBE_ERROR({proc.stderr.strip()[:120]})"], "warnings": [], "metrics": {}}

    info = json.loads(proc.stdout)
    fmt = info.get("format") or {}
    streams = info.get("streams") or []
    vstreams = [s for s in streams if s.get("codec_type") == "video"]
    astreams = [s for s in streams if s.get("codec_type") == "audio"]
    sstreams = [s for s in streams if s.get("codec_type") == "subtitle"]

    if not vstreams:
        return {"decision": "REJECT", "reasons": ["NO_VIDEO_STREAM"], "warnings": [], "metrics": {}}

    vs = vstreams[0]
    dur = float(fmt.get("duration") or 0.0)
    w = int(vs.get("width") or 0)
    h = int(vs.get("height") or 0)
    short_side = min(w, h)
    codec = str(vs.get("codec_name") or "unknown").lower()
    fps = _parse_fps(vs.get("avg_frame_rate") or vs.get("r_frame_rate"))
    v_start = float(vs.get("start_time") or 0.0)
    nonzero_start = bool(fps and fps > 0 and v_start >= (1.0 / fps))

    reasons: list[str] = []
    warnings: list[str] = []

    if nonzero_start:
        warnings.append(f"NONZERO_VIDEO_START_TIME(start={v_start:.4f}s >= 1/fps={1.0/fps:.4f}s; align to 0 before reserve)")

    if dur < rl["duration_min_sec"] or dur > rl["duration_max_sec"]:
        reasons.append(f"DURATION_OUT_OF_RANGE({dur:.1f}s)")
    elif dur < rl["sweet_spot_min_sec"] or dur > rl["sweet_spot_max_sec"]:
        warnings.append(f"DURATION_OUTSIDE_SWEET_SPOT({dur:.1f}s)")

    if short_side < rl["min_short_side_px"]:
        reasons.append(f"LOW_RESOLUTION({w}x{h})")

    if codec != "h264":
        warnings.append(f"NON_H264_CODEC({codec})")

    if not astreams:
        warnings.append("NO_AUDIO_STREAM")

    # Sidecar or embedded subtitle text scan
    if sub_path is None:
        for ext in (".en.vtt", ".en.srt", ".vtt", ".srt"):
            cand_sub = video_path.with_suffix("") .parent / f"{video_path.stem}{ext}"
            if cand_sub.is_file():
                sub_path = cand_sub
                break

    sub_text = ""
    if sub_path and sub_path.is_file():
        sub_text = _clean_sub_text(sub_path.read_text(encoding="utf-8", errors="ignore"))
    elif sstreams and ffmpeg:
        idx = sstreams[0].get("index")
        p = subprocess.run([ffmpeg, "-v", "error", "-i", str(video_path), "-map", f"0:{idx}", "-f", "srt", "-"], capture_output=True, text=True, check=False)
        if p.returncode == 0 and p.stdout:
            sub_text = _clean_sub_text(p.stdout)

    if not sstreams and not sub_path:
        if require_en_sub:
            reasons.append("NO_SOFT_SUBTITLES_FOUND(0-token gate: verify burned English captions or reject ASMR/no-speech)")
        else:
            warnings.append("NO_SOFT_SUBTITLES_FOUND")

    wpm = None
    wc = None
    if sub_text:
        words = re.findall(r"[A-Za-z0-9']+", sub_text)
        wc = len(words)
        if dur > 0:
            wpm = round(wc / (dur / 60.0), 1)
            if wpm > rl["max_wpm_reject"]:
                reasons.append(f"EXTREME_SPEECH_DENSITY({wpm} WPM)")
            elif wpm > rl["max_wpm_warning"]:
                warnings.append(f"HIGH_SPEECH_DENSITY({wpm} WPM)")
        sex_hits = _scan(sub_text, rl["sexual_redline_terms"])
        vio_hits = _scan(sub_text, rl["subtitle_violence_terms"])
        if sex_hits:
            reasons.append(f"SUBTITLE_SEXUAL_REDLINE({','.join(sex_hits[:5])})")
        if vio_hits:
            warnings.append(f"SUBTITLE_VIOLENCE_SIGNAL({','.join(vio_hits[:5])})")

    vis_meta: dict[str, Any] = {}
    if visual_check and ffmpeg and dur > 0:
        creationflags = getattr(subprocess, "BELOW_NORMAL_PRIORITY_CLASS", 0)
        # Prefer CUDA hardware decode when running on GPU host, fallback cleanly to CPU with -threads 2
        hw_args = ["-hwaccel", "cuda"] if os.name == "nt" else []
        p1 = subprocess.run(
            [ffmpeg, "-hide_banner", "-nostats", "-threads", "2", *hw_args, "-i", str(video_path), "-vf", "fps=2,scale=320:-2,freezedetect=n=-35dB:d=8", "-an", "-f", "null", "-"],
            capture_output=True, text=True, encoding="utf-8", errors="replace", check=False, creationflags=creationflags,
        )
        if p1.returncode != 0 and hw_args:
            p1 = subprocess.run(
                [ffmpeg, "-hide_banner", "-nostats", "-threads", "2", "-i", str(video_path), "-vf", "fps=2,scale=320:-2,freezedetect=n=-35dB:d=8", "-an", "-f", "null", "-"],
                capture_output=True, text=True, encoding="utf-8", errors="replace", check=False, creationflags=creationflags,
            )
        freeze_durs = [float(m) for m in re.findall(r"freeze_duration:\s*([0-9.]+)", p1.stderr)]
        fr = round(min(1.0, sum(freeze_durs) / dur), 3)
        vis_meta["freeze_ratio"] = fr
        vis_meta["freeze_segments"] = len(freeze_durs)
        if fr > rl["max_freeze_ratio_reject"]:
            reasons.append(f"HIGH_STATIC_FREEZE_RATIO({fr:.1%})")
        elif fr > rl["max_freeze_ratio_warning"]:
            warnings.append(f"MODERATE_STATIC_RATIO({fr:.1%})")

        sample_sec = min(180.0, dur)
        p2 = subprocess.run(
            [ffmpeg, "-hide_banner", "-nostats", "-threads", "2", *hw_args, "-t", f"{sample_sec:.1f}", "-i", str(video_path), "-vf", "fps=2,scale=320:-2,select='gt(scene,0.35)',showinfo", "-an", "-f", "null", "-"],
            capture_output=True, text=True, encoding="utf-8", errors="replace", check=False, creationflags=creationflags,
        )
        if p2.returncode != 0 and hw_args:
            p2 = subprocess.run(
                [ffmpeg, "-hide_banner", "-nostats", "-threads", "2", "-t", f"{sample_sec:.1f}", "-i", str(video_path), "-vf", "fps=2,scale=320:-2,select='gt(scene,0.35)',showinfo", "-an", "-f", "null", "-"],
                capture_output=True, text=True, encoding="utf-8", errors="replace", check=False, creationflags=creationflags,
            )
        cuts = len(re.findall(r"pts_time:", p2.stderr))
        cr = round(cuts / sample_sec, 3)
        vis_meta["scene_cuts_per_sec"] = cr
        if cr > rl["max_scene_cuts_per_sec_reject"]:
            reasons.append(f"FAST_MONTAGE_CUTS({cr:.2f}/s)")

    if reasons:
        decision = "REJECT"
    elif len(warnings) >= 2 or any("HIGH_SPEECH_DENSITY" in x or "VIOLENCE" in x for x in warnings):
        decision = "REVIEW"
    else:
        decision = "PASS"

    return {
        "decision": decision,
        "reasons": reasons,
        "warnings": warnings,
        "metrics": {
            "duration_sec": round(dur, 2),
            "width": w,
            "height": h,
            "short_side": short_side,
            "codec": codec,
            "fps": round(fps, 3) if fps else None,
            "video_start_time": round(v_start, 5),
            "nonzero_start_time": nonzero_start,
            "audio_streams": len(astreams),
            "embedded_subtitles": len(sstreams),
            "word_count": wc,
            "wpm": wpm,
            "visual": vis_meta,
        },
    }


def prefilter_downloaded(
    db: SourcingDB,
    visual_check: bool = False,
    require_en_sub: bool = False,
    limit: int = 100,
) -> dict[str, int]:
    """Run offline hard pre-filter on all downloaded candidates and persist results to DB."""
    rows = db.fetch_candidates(statuses=["downloaded"], limit=limit, order_by="id ASC")
    counts = {"PASS": 0, "REVIEW": 0, "REJECT": 0}
    status_map = {"PASS": "prefilter_pass", "REVIEW": "prefilter_review", "REJECT": "prefilter_reject"}

    for row in rows:
        vp = Path(row.get("local_video_path") or "")
        sp = Path(row["local_sub_path"]) if row.get("local_sub_path") else None
        if not vp.is_file():
            db.update_candidate(row["id"], {"status": "prefilter_reject", "reject_reason": "LOCAL_FILE_MISSING"})
            counts["REJECT"] += 1
            continue

        res = analyze_local_video(vp, sub_path=sp, visual_check=visual_check, require_en_sub=require_en_sub)
        dec = res["decision"]
        counts[dec] += 1
        m = res.get("metrics") or {}
        db.update_candidate(
            row["id"],
            {
                "status": status_map[dec],
                "duration_sec": m.get("duration_sec") or row.get("duration_sec"),
                "width": m.get("width") or row.get("width"),
                "height": m.get("height") or row.get("height"),
                "codec": m.get("codec") or row.get("codec"),
                "wpm": m.get("wpm") if m.get("wpm") is not None else row.get("wpm"),
                "reject_reason": "; ".join(res["reasons"]),
                "warnings_json": json.dumps(res["warnings"], ensure_ascii=False),
                "prefilter_json": json.dumps(res, ensure_ascii=False),
            },
        )
        print(f"[{dec:6s}] id={row['id']} {vp.name} | {'; '.join(res['reasons'] or res['warnings'] or ['OK'])}")

    db.log_run(
        stage="prefilter",
        inserted=counts["PASS"],
        rejected=counts["REJECT"],
        notes=f"visual_check={visual_check}, review={counts['REVIEW']}",
    )
    return counts
