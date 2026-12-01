"""Validate one supplier ZIP before its questions can reach a content audit."""
from __future__ import annotations

import json
import lzma
import math
import re
from decimal import Decimal
from fractions import Fraction
from pathlib import Path
import shutil
import stat
import struct
import subprocess
import tempfile
import zipfile
import zlib

from media import executable

RULE_VERSION = "videoqa-supplier-6.3-captions-silent-qa"
VIDEO_FIELDS = ("video_id", "video_title", "video_file", "duration_sec", "video_category", "video_subcategory")
TAXONOMY = Path(__file__).resolve().parents[1] / "references" / "video-taxonomy.json"
QUESTION_TAXONOMY = TAXONOMY.with_name("question-taxonomy.json")
DURATION_TOLERANCE = Decimal("0.1")
MIN_DURATION_SEC = 300
MAX_DURATION_SEC = 900
MIN_QUESTION_RECORDS = 10
ID_PATTERN = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:-]*")
ID_HINT = "编号须以英文字母或数字开头，其余字符限英文字母、数字、点、下划线、冒号和连字符。"


class SubmissionError(ValueError):
    """Actionable defects in the supplied files, separate from tool and storage errors."""

    def __init__(self, issues, *, counts=None):
        self.issues = issues
        self.counts = counts
        super().__init__("；".join(f"{i['location']}：{i['message']}" for i in issues))


class ProbeUnavailable(RuntimeError):
    """The runtime could not perform media validation."""


def defect(location, message):
    return SubmissionError([{"location": location, "message": message}])


def payload_members(z):
    files, directories, seen = {}, set(), set()
    for info in z.infolist():
        raw = info.orig_filename
        name = raw[:-1] if info.is_dir() else raw
        parts = name.split("/")
        mode = stat.S_IFMT(info.external_attr >> 16)
        if (raw != info.filename or "\\" in raw or ":" in parts[0]
                or any(part in ("", ".", "..") for part in parts)
                or mode not in (0, stat.S_IFDIR if info.is_dir() else stat.S_IFREG)):
            raise defect("ZIP", f"路径或条目类型无效：{raw!r}。请仅放入普通文件。")
        if name in seen:
            raise defect("ZIP", f"条目 {name!r} 重复，或同时作为文件和目录。")
        seen.add(name)
        if info.flag_bits & (1 | 0x40):
            raise defect(name, "压缩条目已加密，请移除密码后提交。")
        if info.flag_bits & 0x20:
            raise defect(name, "条目为差分补丁，请提交包含完整文件的 ZIP。")
        if parts[0] == "__MACOSX" or parts[-1] == ".DS_Store":
            continue
        if info.is_dir():
            directories.add(name)
        else:
            files[name] = info
    return payload_layout(files, directories, "ZIP")


def payload_layout(files, directories, location):
    """Apply the same two-file layout to an archive or a platform-mounted tree."""
    expected = {"questions.json", "video.mp4"}
    parents = {name.rpartition("/")[0] for name in files}
    if (len(parents) != 1 or "/" in next(iter(parents), "")
            or not directories.issubset(parents)
            or {name.rsplit("/", 1)[-1] for name in files} != expected):
        actual = ", ".join(repr(n) for n in list(files)[:8]) or "无文件"
        raise defect(location, "将 video.mp4 和 questions.json 放在根目录或同一层题包文件夹，"
                     f"移除其他业务文件及目录。当前文件：{actual}。")
    return {name.rsplit("/", 1)[-1]: value for name, value in files.items()}


def unique_object(pairs):
    obj = {}
    for key, value in pairs:
        if key in obj:
            raise ValueError(f"出现重复字段 {key!r}")
        obj[key] = value
    return obj


def invalid_constant(value):
    raise ValueError(f"{value} 不是合法 JSON 数值")


def load_annotation(path):
    try:
        with path.open(encoding="utf-8-sig") as f:
            return json.load(f, object_pairs_hook=unique_object, parse_constant=invalid_constant)
    except (ValueError, RecursionError) as exc:
        raise defect("questions.json", f"请修正 UTF-8 JSON：{exc}") from exc


def valid_text(value):
    if not isinstance(value, str) or not value.strip():
        return False
    try:
        value.encode("utf-8")
    except UnicodeEncodeError:
        return False
    return True


def number(value):
    return type(value) is int or (type(value) is float and math.isfinite(value))


def valid_id(value):
    return isinstance(value, str) and ID_PATTERN.fullmatch(value) is not None


def taxonomy_children(path):
    try:
        categories = json.loads(path.read_text(encoding="utf-8"))
        children = {c["value"]: {s["value"] for s in c["subcategories"]} for c in categories}
        if not children or not all(children.values()):
            raise ValueError("缺少分类值")
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise RuntimeError(f"无法读取 Skill 自带的分类表 {path.name}：{exc}") from exc
    return children


def metadata_issues(document):
    issues = []
    if not valid_id(document.get("video_id")):
        issues.append({"location": "video_id", "message": ID_HINT})
    for field in ("video_title", "video_category", "video_subcategory"):
        if not valid_text(document.get(field)):
            issues.append({"location": field, "message": "请填写非空文本。"})
    if document.get("video_file") != "video.mp4":
        issues.append({"location": "video_file", "message": "请填写包中原片的固定文件名 video.mp4。"})
    duration = document.get("duration_sec")
    if not number(duration) or duration <= 0:
        issues.append({"location": "duration_sec", "message": "请填写完整原片的正有限时长，以秒为单位。"})
    # This is a bundled project reference. I/O or schema failures here are runtime faults.
    children = taxonomy_children(TAXONOMY)
    category, subcategory = document.get("video_category"), document.get("video_subcategory")
    if valid_text(category):
        if category not in children:
            issues.append({"location": "video_category", "message": "请选择分类表规定的视频大类英文值。"})
        elif valid_text(subcategory) and subcategory not in children[category]:
            issues.append({"location": "video_subcategory", "message": f"请选择 {category} 下的视频子类英文值。"})
    return issues


def question_record_count(document):
    """One record per ordinary/timed parent or dialogue turn in a validated document."""
    return len(document.get("questions", [])) + sum(len(turns) for turns in document.get("dialogues", []))


def validate_annotation(document):
    issues, locations, endpoints = [], {}, []

    def add(path, message):
        issues.append({"location": path, "message": message})

    def fields(obj, path, allowed):
        if not isinstance(obj, dict):
            add(path, "应为 JSON 对象。")
            return False
        unknown = sorted(set(obj) - allowed)
        if unknown:
            add(path, f"移除未定义字段 {', '.join(ascii(k) for k in unknown)}。")
        return True

    def check_reference(record, path, cutoff=None):
        if not valid_text(record.get("answer_text")):
            add(f"{path}.answer_text", "请填写非空文本。")
        evidence = record.get("evidence")
        if not isinstance(evidence, list) or not evidence:
            add(f"{path}.evidence", "请提供至少一个参考证据片段。")
            return
        for index, segment in enumerate(evidence):
            ep = f"{path}.evidence[{index}]"
            if not fields(segment, ep, {"start_sec", "end_sec", "evidence_text"}):
                continue
            start, end = segment.get("start_sec"), segment.get("end_sec")
            if not (number(start) and number(end) and 0 <= start <= end):
                add(ep, "起止秒数须为有限数字，且 0 ≤ start_sec ≤ end_sec。")
            elif cutoff is not None and end > cutoff:
                add(f"{ep}.end_sec", f"证据结束时间超过该实例的提问时刻 {cutoff} 秒。")
            else:
                endpoints.append((f"{ep}.end_sec", end))
            if "evidence_text" in segment and not valid_text(segment["evidence_text"]):
                add(f"{ep}.evidence_text", "如填写证据说明，请使用非空文本。")

    def check_instances(instances, path):
        if not isinstance(instances, list) or not instances:
            add(f"{path}.instances", "多时刻题至少需要一个作答实例。")
            return 0
        seen_ids, last_time = set(), None
        for index, instance in enumerate(instances):
            ip = f"{path}.instances[{index}]"
            if not fields(instance, ip, {"instance_id", "query_time_sec", "answer_text", "evidence"}):
                continue
            iid = instance.get("instance_id")
            if not valid_id(iid):
                add(f"{ip}.instance_id", ID_HINT)
            else:
                if iid in seen_ids:
                    add(f"{ip}.instance_id", f"该题内的实例编号 {iid!r} 重复。")
                seen_ids.add(iid)
                ip = f"{ip} ({iid})"
            cutoff = instance.get("query_time_sec")
            if not number(cutoff) or cutoff < 0:
                add(f"{ip}.query_time_sec", "请填写从视频开头起算的非负有限秒数。")
                cutoff = None
            else:
                if last_time is not None and cutoff <= last_time:
                    add(f"{ip}.query_time_sec", "同题的提问时刻须严格递增。")
                last_time = cutoff
                endpoints.append((f"{ip}.query_time_sec", cutoff))
            check_reference(instance, ip, cutoff)
        return len(instances)

    def check_question(q, path, previous):
        timed = previous is None and isinstance(q, dict) and "instances" in q
        allowed = {"question_id", "question_text", "question_subcategory"}
        allowed.update({"instances"} if timed else {"answer_text", "evidence"})
        if previous is not None:
            allowed.add("depends_on_question_ids")
        if not fields(q, path, allowed):
            return 0
        if not valid_text(q.get("question_text")):
            add(f"{path}.question_text", "请填写非空文本。")
        subcategory = q.get("question_subcategory")
        if not isinstance(subcategory, str) or subcategory not in question_types:
            add(f"{path}.question_subcategory", "请选择题型表中的具体英文题型。")
        qid = q.get("question_id")
        if not valid_id(qid):
            add(f"{path}.question_id", ID_HINT)
        else:
            if qid in locations:
                add(f"{path}.question_id", f"题号 {qid!r} 与 {locations[qid]} 重复。")
            else:
                locations[qid] = path
            path = f"{path} ({qid})"
        if timed:
            return check_instances(q["instances"], path)
        check_reference(q, path)
        if previous is not None:
            if "depends_on_question_ids" in q:
                deps = q["depends_on_question_ids"]
                if (not isinstance(deps, list) or not all(valid_id(d) and d in previous for d in deps)
                        or len(set(deps)) != len(deps)):
                    add(f"{path}.depends_on_question_ids", "只能引用同一对话的前轮题号，每个题号至多一次；首轮填 []。")
            if valid_id(qid):
                previous.add(qid)
        return 1

    if not fields(document, "questions.json", {"questions", "dialogues", *VIDEO_FIELDS}):
        raise SubmissionError(issues)
    issues.extend(metadata_issues(document))
    question_types = set().union(*taxonomy_children(QUESTION_TAXONOMY).values())
    total = 0
    for group in ("questions", "dialogues"):
        entries = document.get(group, [])
        if not isinstance(entries, list):
            add(group, "应为数组。")
            continue
        if group == "questions":
            for index, q in enumerate(entries):
                total += check_question(q, f"questions[{index}]", None)
            continue
        for index, turns in enumerate(entries):
            group_path = f"dialogues[{index}]"
            if not isinstance(turns, list) or len(turns) < 2:
                add(group_path, "每组多轮对话须包含至少两轮；单轮题放入 questions。")
                continue
            previous = set()
            for turn, q in enumerate(turns):
                total += check_question(q, f"{group_path}[{turn}]", previous)
    if issues:
        raise SubmissionError(issues)
    records = question_record_count(document)
    if records < MIN_QUESTION_RECORDS:
        raise SubmissionError([{"location": "questions.json",
                                "message": f"每条视频至少需要 {MIN_QUESTION_RECORDS} 道题，目前只有 {records} 道"
                                           f"（{total} 个作答实例）。普通题和同题多时点父题各计一道，对话各轮各计一道。"}],
                              counts={"question_record_count": records, "question_count": total})
    return total, endpoints


def check_mp4_boxes(path):
    """Catch incomplete container boxes, including a truncated mdat after a valid moov."""
    total = path.stat().st_size
    has_data = False
    with path.open("rb") as f:
        offset = 0
        while offset < total:
            header = f.read(8)
            if len(header) != 8:
                raise defect("video.mp4", "MP4 数据不完整，请重新导出原片。")
            size, kind = struct.unpack(">I4s", header)
            header_size = 8
            if size == 1:
                extended = f.read(8)
                if len(extended) != 8:
                    raise defect("video.mp4", "MP4 扩展头不完整，请重新导出原片。")
                size, = struct.unpack(">Q", extended)
                header_size = 16
            elif size == 0:
                size = total - offset
            if size < header_size or size > total - offset:
                raise defect("video.mp4", "文件不是完整的 MP4 容器，请重新导出原片。")
            if kind == b"mdat" and size > header_size:
                has_data = True
            offset += size
            f.seek(offset)
    if not has_data:
        raise defect("video.mp4", "缺少 MP4 媒体数据，请提交含实际视频的文件。")


def probe_time(value):
    try:
        return Fraction(str(value))
    except (ValueError, ZeroDivisionError):
        return None


def visual_interval(stream, fmt, duration):
    # FFmpeg's -copyts -start_at_zero puts the container start at zero. A separate
    # audio track may extend far beyond the pictures in either direction.
    origin = probe_time(fmt.get("start_time")) or 0
    base = probe_time(stream.get("time_base"))
    start = probe_time(stream.get("start_time"))
    length = probe_time(stream.get("duration"))
    if base is not None and base > 0:
        start_pts = probe_time(stream.get("start_pts"))
        duration_ts = probe_time(stream.get("duration_ts"))
        if start_pts is not None:
            start = start_pts * base
        if duration_ts is not None and duration_ts > 0:
            length = duration_ts * base
    start = (origin if start is None else start) - origin
    container_end = Fraction(str(duration))
    end = min(container_end, start + length) if length is not None and length > 0 else container_end
    start = max(0, start)
    if end <= start:
        raise ProbeUnavailable("无法从媒体时间戳确定视频轨道在容器内的可见区间。")
    return float(start), float(end)


# Matches --enable-decoder in build_ffmpeg.py; AV1 is not included.
DECODABLE_VIDEO = {"h264", "hevc", "mpeg1video", "mpeg2video", "mpeg4", "mjpeg", "vp8", "vp9"}

def media_details(path, scratch):
    check_mp4_boxes(path)
    try:
        probe = executable("ffprobe", scratch)
    except ValueError as exc:
        raise ProbeUnavailable(str(exc)) from exc
    result = subprocess.run([probe, "-v", "error", "-protocol_whitelist", "file,pipe",
                             "-show_error", "-show_entries",
                             "format=format_name,duration,start_time:format_tags=major_brand:"
                             "stream=codec_type,codec_name,width,height,time_base,start_pts,duration_ts,start_time,duration:"
                             "stream_disposition=attached_pic,timed_thumbnails,still_image,original,default:"
                             "stream_tags=language,title,handler_name",
                             "-of", "json", str(path)], capture_output=True)
    try:
        metadata = json.loads(result.stdout)
        if not isinstance(metadata, dict):
            raise ValueError("预期 JSON 对象")
    except ValueError as exc:
        raise ProbeUnavailable(f"ffprobe 未返回有效的媒体探测结果（退出码 {result.returncode}）。") from exc
    if result.returncode:
        error = metadata.get("error", {})
        if error.get("code") in (-1094995529, -541478725):  # AVERROR_INVALIDDATA, AVERROR_EOF
            raise defect("video.mp4", "无法识别视频容器或媒体数据已损坏，请重新导出 MP4。")
        raise ProbeUnavailable(f"ffprobe 运行失败：{error.get('string') or result.stderr.decode(errors='replace')}")
    fmt = metadata.get("format", {})
    brand = fmt.get("tags", {}).get("major_brand", "").strip().lower()
    if ("mp4" not in fmt.get("format_name", "").split(",") or not brand
            or brand in {"qt", "mjp2", "mj2s"} or brand.startswith(("3gp", "3g2"))):
        raise defect("video.mp4", "请导出为 MP4 视频容器。")
    streams = metadata.get("streams")
    if not isinstance(streams, list) or any(not isinstance(s, dict) for s in streams):
        raise ProbeUnavailable("ffprobe 未返回有效的媒体轨道清单。")
    attached = ("attached_pic", "timed_thumbnails", "still_image")
    video = next((s for s in streams if s.get("codec_type") == "video" and s.get("width", 0) > 0
                  and s.get("height", 0) > 0 and not any(s.get("disposition", {}).get(flag) for flag in attached)), None)
    if video is None:
        raise defect("video.mp4", "未发现有效的视频轨道，请提交有画面的 MP4。")
    codec = str(video.get("codec_name") or "").lower()
    if codec and codec not in DECODABLE_VIDEO:
        # Only decoders built into the packaged FFmpeg can be checked frame by frame.
        raise defect("video.mp4", f"视频编码为 {codec.upper()}，质检无法解码画面。请转码为 H.264（AVC）MP4 后重新提交。")
    try:
        duration = float(fmt.get("duration", ""))
    except (ValueError, TypeError):
        duration = 0
    if not math.isfinite(duration) or duration <= 0:
        raise defect("video.mp4", "无法读取正的视频时长，请重新导出原片。")
    # media.py's --track maps 0:a:N. This index counts audio streams only.
    audio_flags = [s.get("disposition", {}) for s in streams if s.get("codec_type") == "audio"]
    primary = max(range(len(audio_flags)), default=None,
                  key=lambda i: (audio_flags[i].get("original", 0), audio_flags[i].get("default", 0)))
    # Subtitle selectors use the per-type index (0:s:N), including untagged tracks.
    subtitles = []
    for stream in streams:
        if stream.get("codec_type") == "subtitle":
            tags = stream.get("tags") or {}
            subtitles.append({"track_index": len(subtitles), "codec": stream.get("codec_name", ""),
                              "language": tags.get("language", ""), "title": tags.get("title") or tags.get("handler_name", "")})
    visual_start, visual_end = visual_interval(video, fmt, duration)
    return {"duration_sec": duration, "visual_start_sec": visual_start, "visual_end_sec": visual_end,
            "audio_track": primary, "audio_tracks": list(range(len(audio_flags))), "subtitle_tracks": subtitles}


def video_duration(path, scratch):
    return media_details(path, scratch)["duration_sec"]


def check_first_frame(path, scratch):
    """Prove that real picture data decodes. Container metadata alone can survive corruption."""
    try:
        ffmpeg = executable("ffmpeg", scratch)
    except ValueError as exc:
        raise ProbeUnavailable(str(exc)) from exc
    cmd = [ffmpeg, "-hide_banner", "-v", "error", "-nostdin", "-xerror", "-abort_on", "empty_output",
           "-protocol_whitelist", "file,pipe", "-i", str(path), "-map", "0:V:0", "-frames:v", "1",
           "-vf", "scale=16:16", "-c:v", "mjpeg", "-f", "image2", "-update", "1", "pipe:1"]
    with tempfile.TemporaryFile(dir=scratch) as log:
        result = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=log)
        if result.returncode == 0 and result.stdout.startswith(b"\xff\xd8") and result.stdout.endswith(b"\xff\xd9"):
            return
        log.seek(max(0, log.tell() - 16384))
        details = log.read().decode(errors="replace").strip()
    diagnostic = details.lower()
    if result.returncode > 0 and not any(s in diagnostic for s in ("no decoder", "decoder not found", "unknown decoder")):
        if any(s in diagnostic for s in ("invalid data found when processing input", "invalid nal unit",
                                         "corrupt input packet", "packet corrupt")):
            raise defect("video.mp4", "首帧解码发现媒体数据损坏，请重新导出可播放的完整 MP4。")
    # Runtime errors and unclassified diagnostics do not establish a supplier defect.
    raise ProbeUnavailable(f"无法完成 MP4 首帧解码（FFmpeg 退出码 {result.returncode}）：{details[-900:]}")


def validate_video(document, count, endpoints, video, scratch):
    media = media_details(video, scratch)
    duration = media["duration_sec"]
    counts = {"question_record_count": question_record_count(document), "question_count": count}
    issues = [{"location": location, "message": f"时间超出原片实测时长 {duration:g} 秒。"}
              for location, end in endpoints if end > duration]
    if not MIN_DURATION_SEC <= duration <= MAX_DURATION_SEC:
        issues.append({"location": "video.mp4", "message": f"原片实测时长 {duration} 秒，须在 "
                       f"{MIN_DURATION_SEC} 至 {MAX_DURATION_SEC} 秒之间（含两端）。"})
    submitted = document["duration_sec"]
    if abs(Decimal(str(submitted)) - Decimal(str(duration))) > DURATION_TOLERANCE:
        issues.append({"location": "duration_sec",
                       "message": f"提交值为 {submitted} 秒，原片实测为 {duration} 秒，允许误差为 0.1 秒。"})
    if issues:
        raise SubmissionError(issues, counts=counts)
    check_first_frame(video, scratch)
    return {**media, **counts}


def validate_payload(source, scratch):
    """Read mounted files in place; never copy the original video into reports."""
    for name in ("questions.json", "video.mp4"):
        if (source / name).stat().st_size == 0:
            raise defect(name, "文件为空，请补交实际文件。")
    document = load_annotation(source / "questions.json")
    count, endpoints = validate_annotation(document)
    return validate_video(document, count, endpoints, source / "video.mp4", scratch)


def validate_submission(archive: Path, destination: Path):
    """On success atomically create a normalized two-file directory. Never overwrite."""
    archive, destination = Path(archive), Path(destination)
    if destination.exists():
        raise FileExistsError(f"本轮数据目录已存在：{destination}")
    destination.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=destination.parent) as temporary:
        scratch = Path(temporary)
        stage = scratch / "payload"
        stage.mkdir()
        try:
            with zipfile.ZipFile(archive) as z:
                entries = payload_members(z)
                if sum(i.file_size for i in entries.values()) > shutil.disk_usage(scratch).free:
                    raise OSError("本轮可写空间不足，无法完整解开供应商题包。")
                for name in ("questions.json", "video.mp4"):
                    info = entries[name]
                    if info.file_size == 0:
                        raise defect(name, "文件为空，请补交实际文件。")
                    if info.compress_type not in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED,
                                                  zipfile.ZIP_BZIP2, zipfile.ZIP_LZMA):
                        raise defect(name, "无法读取此 ZIP 压缩方式，请使用标准 Deflate 或存储模式重打包。")
                    with z.open(info) as src, (stage / name).open("xb") as dst:
                        try:
                            shutil.copyfileobj(src, dst, length=1 << 20)
                        except OSError as exc:
                            # bz2 signals damaged compressed bytes as OSError without an errno.
                            if info.compress_type == zipfile.ZIP_BZIP2 and str(exc) == "Invalid data stream":
                                raise defect(name, "压缩数据损坏，请重新打包。") from exc
                            raise
                    if name == "questions.json":
                        document = load_annotation(stage / name)
                        count, endpoints = validate_annotation(document)
        except (zipfile.BadZipFile, EOFError, zlib.error, lzma.LZMAError, UnicodeDecodeError) as exc:
            raise defect("ZIP", f"归档结构或文件校验失败，请重新打包：{exc}") from exc
        details = validate_video(document, count, endpoints, stage / "video.mp4", scratch)
        stage.rename(destination)
    return details
