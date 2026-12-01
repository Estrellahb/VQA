"""Build a picture-only review plan and total the words actually read on screen."""
from __future__ import annotations

import json
import math
import unicodedata
from decimal import Decimal, InvalidOperation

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
    windows = []
    while start < end:
        stop = min(start + 10, end)
        windows.append({"start_sec": int(start) if start == int(start) else float(start),
                        "end_sec": int(stop) if stop == int(stop) else float(stop)})
        start = stop
    return {
        "video": video,
        "durationSec": duration,
        "binding": {"videoSha256": media["sha256"]},
        "windows": windows,
    }


def time_in_window(value, start, end):
    return type(value) in (int, float) and start <= value < end


def normalized(text):
    return " ".join(unicodedata.normalize("NFKC", text).split())


def reviewed_frames(window, target):
    start, end = target["start_sec"], target["end_sec"]
    if (not isinstance(window, dict) or any(type(window.get(k)) not in (int, float)
            or window[k] != v for k, v in target.items())):
        raise ValueError(f"画面核验缺少或错置了 {start}–{end} 秒窗口。")
    if not valid_text(window.get("reason")):
        raise ValueError(f"{start}–{end} 秒须填写实际画面观察；没有可读文字也请说明。")
    times = window.get("frame_times")
    if not isinstance(times, list) or not all(time_in_window(t, start, end) for t in times):
        raise ValueError(f"{start}–{end} 秒的 frame_times 只能包含此窗口内实际查看的取帧时点。")
    if any(left >= right for left, right in zip(times, times[1:])):
        raise ValueError(f"{start}–{end} 秒的 frame_times 必须按时间递增且不重复。")
    left, right = Decimal(str(start)), Decimal(str(end))
    observed_buckets = {int(Decimal(str(t)) - left) for t in times}
    span = right - left
    nearest = span.to_integral_value()
    if abs(span - nearest) < Decimal("1e-9"):
        span = nearest
    for bucket in range(math.ceil(span)):
        if bucket not in observed_buckets:
            raise ValueError(f"{left + bucket}–{min(left + bucket + 1, right)} 秒缺少已查看的画面，请取帧后补查。")
    return times


def reviewed_entry(entry, frame_times, timeline, last_seen):
    if not isinstance(entry, dict):
        raise ValueError("画面文字条目须为对象。")
    at = entry.get("at_sec")
    if type(at) not in (int, float) or at not in frame_times:
        raise ValueError("画面文字 at_sec 必须指向本窗口已实际查看的取帧时点。")
    text = entry.get("text")
    display = entry.get("display_text", text)
    region = entry.get("region", "main")
    if not all(valid_text(value) for value in (text, display, region)):
        raise ValueError(f"{at} 秒须提供可辨的画面原文和有效的文字区域。")
    if normalized(text) not in normalized(display):
        raise ValueError(f"{at} 秒的新增原文 text 须能在同帧的 display_text 中找到。")
    english, other = entry.get("english_words"), entry.get("other_words")
    if any(type(n) is not int or n < 0 for n in (english, other)):
        raise ValueError(f"{at} 秒的英语与其他语言词数须为非负整数。")
    if not 0 < english + other <= sum(ch.isalpha() for ch in normalized(text)):
        raise ValueError(f"{at} 秒的计数须与可读原文相符；仅有符号等中立内容请写在窗口观察中。")

    # A scrolling line can introduce the same word as another line. Keep its
    # full on-screen text and stable display region when identifying a repeat.
    key = (normalized(region), normalized(display), normalized(text))
    previous = last_seen.get(key)
    result = {"at_sec": at, "text": text.strip(), "english_words": english, "other_words": other}
    for field in ("display_text", "region"):
        if field in entry:
            result[field] = entry[field].strip()
    if "reappeared_after_sec" in entry:
        gap = entry["reappeared_after_sec"]
        if (previous is None or type(gap) not in (int, float) or gap not in timeline
                or not previous[0] < gap < at):
            raise ValueError(f"{at} 秒的重现须引用两次显示之间、已查看且原文字已消失的画面。")
        result["reappeared_after_sec"] = gap
    elif previous is not None:
        if (english, other) != previous[1:]:
            raise ValueError(f"{at} 秒的相同文字沿用前次计数；真实重现请补充中间画面。")
        last_seen[key] = (at, english, other)
        return None
    last_seen[key] = (at, english, other)
    return result


def checked_review(work, plan):
    try:
        with (work / "language-review.json").open(encoding="utf-8-sig") as f:
            review = json.load(f, object_pairs_hook=unique_object, parse_constant=invalid_constant)
    except (OSError, ValueError) as exc:
        raise ValueError(f"本轮画面语言核验记录不可用：{exc}") from exc
    if not isinstance(review, dict) or review.get("binding") != plan["binding"]:
        raise ValueError("画面语言核验记录未绑定本轮原片。")
    rows = review.get("windows")
    if not isinstance(rows, list) or len(rows) != len(plan["windows"]):
        raise ValueError("画面核验须按本轮清单覆盖主视频轨道有画面的全部窗口。")

    timeline, last_seen = set(), {}
    windows, issues = [], []
    english = other = 0
    for row, target in zip(rows, plan["windows"]):
        times = reviewed_frames(row, target)
        frame_times = set(times)
        timeline.update(frame_times)
        entries = row.get("entries")
        if not isinstance(entries, list):
            raise ValueError(f"{target['start_sec']} 秒窗口缺少 entries；无新增可读文字时填写空数组。")
        counted = []
        previous_at = target["start_sec"]
        for entry in entries:
            result = reviewed_entry(entry, frame_times, timeline, last_seen)
            if entry["at_sec"] < previous_at:
                raise ValueError("请按出现时点排序每个窗口内的文字条目。")
            previous_at = entry["at_sec"]
            if result is None:
                continue
            english += result["english_words"]
            other += result["other_words"]
            counted.append(result)
            if result["other_words"]:
                issues.append({"location": f"video.mp4@{result['at_sec']}s",
                               "reason": f"画面原文「{result['text']}」含 {result['other_words']} 个其他语言词。"})
        windows.append({**target, "reason": row["reason"].strip(), "frame_times": times, "entries": counted})

    total = english + other
    rejected = 100 * other > 15 * total
    if total:
        threshold = "超过" if rejected else "未超过"
        summary = f"所查画面中可辨自然语言共 {total} 词，其他语言占 {other}/{total}，{threshold} 15% 上限。"
    else:
        summary = "所查画面未发现可计数的自然语言文字，未发现非英文问题。"
    return {"status": "rejected" if rejected else "passed", "summary": summary,
            "binding": plan["binding"], "counts": {"english_words": english, "other_words": other,
            "total_words": total}, "windows": windows, "issues": issues if rejected else []}
