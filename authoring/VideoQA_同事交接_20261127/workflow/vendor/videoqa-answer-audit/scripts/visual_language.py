"""Plan visual sampling and validate the model’s qualitative English-caption review."""
from __future__ import annotations

import json
from decimal import Decimal, InvalidOperation

from caption_tracks import read_track_evidence
from submission import invalid_constant, unique_object, valid_text


def language_input(manifest):
    video, media = next(iter(manifest["media"].items()))
    submission = manifest["submission"]
    duration = submission["duration_sec"]
    try:
        start = Decimal(str(submission.get("visual_start_sec", 0)))
        end = Decimal(str(submission.get("visual_end_sec", duration)))
        container_end = Decimal(str(duration))
        if not all(t.is_finite() for t in (start, end, container_end)) or not 0 <= start < end <= container_end:
            raise ValueError("画面核验清单缺少有效的视频轨道时间范围。")
    except InvalidOperation as exc:
        raise ValueError("画面核验清单的视频轨道时间范围无法解析。") from exc
    # A fixed, evenly spaced sample keeps the number of images read per run bounded: the model API rejects
    # requests carrying more than 50 images, and every image read stays in the conversation.
    # Use millisecond locators where they preserve every interval; on very
    # short picture tracks, rounding can collapse two targets onto one frame time.
    span = end - start
    grid = [start + span * i / (2 * SAMPLE_FRAMES) for i in range(2 * SAMPLE_FRAMES + 1)]
    rounded = [start, *(t.quantize(Decimal("0.001")) for t in grid[1:-1]), end]
    if all(a < b for a, b in zip(rounded, rounded[1:])):
        grid = rounded
    windows = []
    for first in range(0, SAMPLE_FRAMES, SHEET_FRAMES):
        left, right = 2 * first, 2 * (first + SHEET_FRAMES)
        windows.append({"start_sec": float(grid[left]), "end_sec": float(grid[right]),
                        "sample_times": [float(t) for t in grid[left + 1:right:2]]})
    return {
        "video": video,
        "durationSec": duration,
        "binding": {"videoSha256": media["sha256"]},
        "windows": windows,
        "subtitle_tracks": submission["subtitle_tracks"],
    }


SAMPLE_FRAMES = 40  # evenly spaced over the picture track
SHEET_FRAMES = 4    # read together as one 2x2 contact sheet


def observed_windows(rows, plan, complete):
    if not isinstance(rows, list):
        raise ValueError("windows 须列出已实际查看的画面窗口。")
    expected = {(w["start_sec"], w["end_sec"]): w for w in plan["windows"]}
    inspected = set()
    results = []
    for row in rows:
        if not isinstance(row, dict) or not valid_text(row.get("reason")):
            raise ValueError("每个已查窗口须记录画面观察及字幕判断理由。")
        start, end = row.get("start_sec"), row.get("end_sec")
        if any(type(n) not in (int, float) for n in (start, end)):
            raise ValueError("窗口的起止秒数无效。")
        bounds = (start, end)
        if bounds not in expected or bounds in inspected:
            raise ValueError(f"出现非本轮或重复的画面窗口：{start}–{end} 秒。")
        inspected.add(bounds)
        times = row.get("frame_times")
        if (not isinstance(times, list) or not times or
                any(type(t) not in (int, float) or not start <= t < end for t in times) or
                any(t >= u for t, u in zip(times, times[1:]))):
            raise ValueError(f"{start}–{end} 秒窗口须列出按时间递增的实查时点。")
        if complete and not set(expected[bounds]["sample_times"]).issubset(times):
            raise ValueError(f"{start}–{end} 秒窗口尚有计划画面未查看。")
        entries = row.get("entries")
        if not isinstance(entries, list):
            raise ValueError("entries 须列出画面中与内容对应的英文字幕证据；未见则填空数组。")
        observations = []
        for entry in entries:
            if not isinstance(entry, dict):
                raise ValueError("画面字幕证据须为对象。")
            at = entry.get("at_sec")
            if type(at) not in (int, float) or at not in times:
                raise ValueError("英文字幕的时间须对应本窗已实际查看的画面。")
            if not valid_text(entry.get("text")) or not valid_text(entry.get("context")):
                raise ValueError("英文字幕须有画面原文和与视频内容的对应关系。")
            observations.append({"at_sec": at, "text": entry["text"].strip(), "context": entry["context"].strip()})
        results.append({"start_sec": start, "end_sec": end, "reason": row["reason"].strip(),
                        "frame_times": times, "entries": observations})
    if complete and inspected != set(expected):
        raise ValueError("仍有画面窗口未核验，不能判定缺少英文字幕。")
    return sorted(results, key=lambda row: row["start_sec"])


def match_cue(cue, actual):
    if not isinstance(cue, dict) or not valid_text(cue.get("text")):
        raise ValueError("已解码的字幕轨须给出实际字幕条目的原文与起止秒数。")
    start, end = cue.get("start_sec"), cue.get("end_sec")
    if any(type(n) not in (int, float) for n in (start, end)):
        raise ValueError("字幕条目的起止秒数无效。")
    quote = " ".join(cue["text"].split())
    for item in actual:
        if (item["start_sec"] == start and item["end_sec"] == end and
                quote in " ".join(item["text"].split())):
            return {"start_sec": start, "end_sec": end, "text": cue["text"].strip()}
    raise ValueError("引用的字幕原文或起止时间与本轮实际导出的字幕条目不符。")


def observed_tracks(work, rows, plan, complete):
    if not isinstance(rows, list):
        raise ValueError("tracks 须列出实际核验的内嵌字幕轨。")
    expected = {t["track_index"] for t in plan["subtitle_tracks"]}
    inspected = set()
    results = []
    for row in rows:
        if not isinstance(row, dict) or not valid_text(row.get("reason")):
            raise ValueError("每个已查字幕轨须说明所见字幕内容与判断理由。")
        track = row.get("track_index")
        if type(track) is not int or track not in expected or track in inspected:
            raise ValueError("字幕轨序号不在本轮清单内，或已重复填写。")
        inspected.add(track)
        evidence = read_track_evidence(work, plan["binding"], track)
        assessment = row.get("assessment")
        result = {"track_index": track, "assessment": assessment, "reason": row["reason"].strip()}
        if evidence["status"] == "unavailable":
            if complete or assessment != "unavailable":
                raise ValueError(f"字幕轨 {track} 尚无法核实：{evidence['reason']}")
        elif evidence["status"] == "empty":
            if assessment != "no_english_caption" or row.get("cue") is not None:
                raise ValueError(f"字幕轨 {track} 没有可引用的字幕条目。")
        elif evidence["status"] == "decoded":
            if assessment not in ("english_caption", "no_english_caption"):
                raise ValueError(f"请判断字幕轨 {track} 的内容是否为与视频对应的英文字幕。")
            result["cue"] = match_cue(row.get("cue"), evidence["cues"])
        else:
            raise ValueError(f"字幕轨 {track} 尚无有效的核验结果。")
        results.append(result)
    if complete and inspected != expected:
        raise ValueError("仍有内嵌字幕轨未核实，不能判定缺少英文字幕。")
    return sorted(results, key=lambda row: row["track_index"])


def checked_review(work, plan):
    try:
        with (work / "language-review.json").open(encoding="utf-8-sig") as f:
            review = json.load(f, object_pairs_hook=unique_object, parse_constant=invalid_constant)
    except (OSError, ValueError) as exc:
        raise ValueError(f"本轮英文字幕核验记录不可用：{exc}") from exc
    if not isinstance(review, dict) or review.get("binding") != plan["binding"]:
        raise ValueError("英文字幕核验记录未绑定本轮原片。")
    decision = review.get("decision")
    if decision not in ("present", "not_found") or not valid_text(review.get("reason")):
        raise ValueError("请填写本轮英文字幕定性判断 decision（present 或 not_found）及 reason。")
    negative = decision == "not_found"
    windows = observed_windows(review.get("windows"), plan, negative)
    tracks = observed_tracks(work, review.get("tracks"), plan, negative)
    visible = next((entry for w in windows for entry in w["entries"]), None)
    embedded = next((t for t in tracks if t["assessment"] == "english_caption"), None)
    if decision == "present" and not (visible or embedded):
        raise ValueError("通过须引用可见英文字幕或可切换字幕轨中的实际英文字幕。")
    if negative and (visible or embedded):
        raise ValueError("记录含有已核实的英文字幕，与 not_found 判定矛盾。")
    reason = review["reason"].strip()
    if visible:
        summary = f"画面已核实英文字幕。{visible['at_sec']} 秒可见「{visible['text']}」。{reason}"
    elif embedded:
        cue = embedded["cue"]
        summary = (f"已核实可切换英文字幕。字幕轨 {embedded['track_index']} 在 "
                   f"{cue['start_sec']}–{cue['end_sec']} 秒显示「{cue['text']}」。{reason}")
    else:
        summary = f"已核查视频画面和内嵌字幕轨，未发现可核实的英文字幕。{reason}"
    issues = [{"location": "video.mp4", "reason": "请提供与视频内容对应的可见英文字幕或 MP4 内嵌英文字幕轨。"}] if negative else []
    return {"status": "rejected" if negative else "passed", "summary": summary, "binding": plan["binding"],
            "counts": None, "windows": windows, "tracks": tracks, "issues": issues}
