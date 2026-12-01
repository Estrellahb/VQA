#!/usr/bin/env python3
"""Read an actual MP4 subtitle stream and cache its time-coded evidence for this review."""
from __future__ import annotations

import argparse
import html
import json
import math
from pathlib import Path
import re
import subprocess
import tempfile

from media import executable
from submission import RULE_VERSION, invalid_constant, unique_object, valid_text


CLOCK = r"\d+:\d{2}:\d{2},\d{3}"
TIMING = re.compile(rf"({CLOCK}) --> ({CLOCK})(?:\s+[^\n]*)?")
CUE_START = re.compile(rf"(?m)^(?=\d+[ \t]*\n{CLOCK} --> )")
STYLE = re.compile(r"</?(?:b|i|u|s|font)(?:\s+[^<>]*)?>|\{\\[^{}]*\}", re.IGNORECASE)


def sec(timestamp):
    hours, minutes, rest = timestamp.split(":")
    seconds, milliseconds = rest.split(",")
    return ((int(hours) * 60 + int(minutes)) * 60 + int(seconds)) + int(milliseconds) / 1000


def parse_srt(raw):
    value = raw.decode("utf-8-sig").replace("\r\n", "\n").replace("\r", "\n").strip()
    if not value:
        return []
    blocks = CUE_START.split(value)
    if blocks.pop(0).strip() or not blocks:
        raise ValueError("字幕导出结果不是可读取的 SRT。")
    cues = []
    for block in blocks:
        lines = block.strip().splitlines()
        timing = TIMING.fullmatch(lines[1]) if len(lines) >= 2 else None
        if not timing:
            raise ValueError("字幕导出的时间码无效。")
        start, end = (sec(t) for t in timing.groups())
        text = html.unescape(STYLE.sub("", "\n".join(lines[2:]))).strip()
        if text and start < end:
            cues.append({"start_sec": start, "end_sec": end, "text": text})
    return cues


def track_file(work, track_index):
    if type(track_index) is not int or track_index < 0:
        raise ValueError("字幕轨序号须为非负整数。")
    return work / f"caption-track-{track_index}.json"


def read_track_evidence(work, binding, track_index):
    path = track_file(work, track_index)
    try:
        record = json.loads(path.read_text(encoding="utf-8"), object_pairs_hook=unique_object,
                            parse_constant=invalid_constant)
    except (OSError, ValueError) as exc:
        raise ValueError(f"字幕轨 {track_index} 缺少有效取证，请运行 caption_tracks.py：{exc}") from exc
    if (not isinstance(record, dict) or record.get("binding") != binding or
            type(record.get("track_index")) is not int or record["track_index"] != track_index):
        raise ValueError(f"字幕轨 {track_index} 取证与本轮原片或轨次不符。")
    status, cues = record.get("status"), record.get("cues")
    if (status not in ("decoded", "empty", "unavailable") or not isinstance(cues, list) or
            bool(cues) != (status == "decoded") or not valid_text(record.get("reason"))):
        raise ValueError(f"字幕轨 {track_index} 的取证状态与实际字幕记录不符。")
    for cue in cues:
        if not isinstance(cue, dict) or not valid_text(cue.get("text")):
            raise ValueError(f"字幕轨 {track_index} 缺少原文。")
        bounds = [cue.get(k) for k in ("start_sec", "end_sec")]
        if not all(type(t) in (int, float) and math.isfinite(t) for t in bounds) or not 0 <= bounds[0] < bounds[1]:
            raise ValueError(f"字幕轨 {track_index} 存在无效时间码。")
    return record


def decode(source, binding, track_index):
    record = {"binding": binding, "track_index": track_index, "cues": []}
    try:
        with tempfile.TemporaryDirectory(prefix="videoqa-captions-") as tmp:
            cmd = [executable("ffmpeg", Path(tmp)), "-nostdin", "-hide_banner", "-v", "error", "-xerror",
                   "-protocol_whitelist", "file,pipe", "-copyts", "-start_at_zero", "-i", str(source),
                   "-map", f"0:s:{track_index}", "-vn", "-an", "-dn", "-c:s", "subrip", "-f", "srt", "pipe:1"]
            result = subprocess.run(cmd, capture_output=True)
        if result.returncode:
            detail = result.stderr.decode(errors="replace").strip()
            raise ValueError(detail[-700:] or f"FFmpeg 返回 {result.returncode}")
        cues = parse_srt(result.stdout)
    except (OSError, ValueError) as exc:
        return {**record, "status": "unavailable", "reason": f"此字幕轨未能解码为可读字幕：{exc}"}
    if not cues:
        return {**record, "status": "empty", "reason": "实际导出完成，没有带可见正文和有效时间段的字幕。"}
    return {**record, "status": "decoded", "cues": cues, "reason": "已从 MP4 的指定字幕流解码正文与时间码。"}


def evidence_for(work, track_index, refresh=False):
    # Local imports keep the gate's read-only evidence reader independent of audit's CLI.
    from audit import digest, inventory, put_json

    cache = track_file(work, track_index)
    manifest, _ = inventory(work)
    gate = manifest.get("submission", {})
    if gate.get("ruleVersion") != RULE_VERSION or gate.get("status") != "passed":
        raise ValueError("请使用本版 prepare 校验当前题包。")
    tracks = gate.get("subtitle_tracks")
    if not isinstance(tracks, list) or not any(t["track_index"] == track_index for t in tracks):
        raise ValueError(f"本轮 MP4 没有序号为 {track_index} 的字幕轨。")
    filename, media = next(iter(manifest["media"].items()))
    source = Path(filename)
    binding = {"videoSha256": media["sha256"]}
    if cache.is_file() and not refresh:
        try:
            record = read_track_evidence(work, binding, track_index)
            if record["status"] != "unavailable":
                return record
        except ValueError:
            pass
    before = source.stat()
    if digest(source) != media["sha256"]:
        raise ValueError("字幕取证前原片已变动，请重新校验当前题包。")
    record = decode(source, binding, track_index)
    after = source.stat()
    if (before.st_dev, before.st_ino, before.st_size, before.st_mtime_ns, before.st_ctime_ns) != (
            after.st_dev, after.st_ino, after.st_size, after.st_mtime_ns, after.st_ctime_ns):
        raise ValueError("字幕取证期间原片发生变动，请重新校验。")
    put_json(cache, record)
    return record


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--work", type=Path, required=True)
    parser.add_argument("--track", type=int, required=True, help="0:s:N 中的 N")
    parser.add_argument("--offset", type=int, default=0, help="从第几个字幕条目开始展示，起点为 0")
    parser.add_argument("--limit", type=int, default=24, help="本页展示条数")
    parser.add_argument("--refresh", action="store_true", help="再次从原片解码")
    args = parser.parse_args()
    if args.offset < 0 or args.limit <= 0:
        parser.error("offset 须非负，limit 须为正。")
    try:
        record = evidence_for(args.work, args.track, args.refresh)
    except (OSError, ValueError) as exc:
        parser.exit(1, f"caption_tracks: {exc}\n")
    cues = record["cues"]
    end = args.offset + args.limit
    print(json.dumps({**record, "cues": cues[args.offset:end], "total_cues": len(cues),
                      "next_offset": end if end < len(cues) else None}, ensure_ascii=False))


if __name__ == "__main__":
    main()
