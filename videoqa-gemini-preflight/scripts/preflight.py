"""Create a per-video pre-test report; a second run can incorporate a bound human review."""
import argparse
from collections import Counter
from contextlib import contextmanager
import hashlib
import html
import json
import math
import os
from pathlib import Path, PurePosixPath
import shutil
import subprocess
import tempfile
from zipfile import BadZipFile, ZipFile


def text(v):
    return isinstance(v, str) and bool(v.strip())


def number(v):
    return type(v) is int or (type(v) is float and math.isfinite(v))


def unique(pairs):
    result = {}
    for k, v in pairs:
        if k in result:
            raise ValueError("JSON 字段重复：" + k)
        result[k] = v
    return result


def read_json(p):
    return json.loads(p.read_text(encoding="utf-8-sig"), object_pairs_hook=unique)


def hash_file(path):
    with path.open("rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()


def note(status, where, finding, action):
    return dict(status=status, location=where, finding=finding, action=action)


@contextmanager
def inputs(path, video, notes):
    if path.suffix.lower() != ".zip" or path.is_dir():
        yield (path / "questions.json" if path.is_dir() else path,
               video or (path if path.is_dir() else path.parent) / "video.mp4")
        return
    with tempfile.TemporaryDirectory() as td, ZipFile(path) as archive:
        folder = Path(td)
        extracted = {}
        names = [n for n in archive.namelist() if not n.startswith("__MACOSX/")]
        candidates = [n for n in names if PurePosixPath(n).name == "questions.json"]
        if len(candidates) != 1:
            raise ValueError("ZIP 中需能定位唯一的 questions.json；请先选出单视频内包")
        qname = candidates[0]
        for dest, name in (("questions.json", qname), ("video.mp4", str(PurePosixPath(qname).with_name("video.mp4")))):
            target = folder / dest
            if names.count(name) == 1:
                try:
                    with archive.open(name) as src, target.open("wb") as out:
                        shutil.copyfileobj(src, out)
                    extracted[dest] = target
                except (OSError, RuntimeError, BadZipFile, EOFError) as exc:
                    notes.append(note("待核", name, str(exc), "恢复该条目的可读原件。"))
            elif names.count(name) > 1:
                notes.append(note("需修改", name, "压缩包有同名条目。", "保留能确认版本的单一原件。"))
        if video and "video.mp4" in extracted:
            notes.append(note("待核", "视频来源", "同时给出了内包原片和外部视频，本轮读取内包原片。", "明确本轮使用的原片，按单一来源重新检查。"))
        yield extracted.get("questions.json"), extracted.get("video.mp4", video)


def probe(video, notes):
    try:
        data = subprocess.run([os.environ.get("VIDEOQA_FFPROBE", "ffprobe"), "-v", "error",
                               "-show_entries", "format=duration:stream=codec_type", "-of", "json",
                               str(video.resolve())], check=True, capture_output=True, timeout=45)
        obj = json.loads(data.stdout)
        duration = float(obj["format"]["duration"])
        if not any(s.get("codec_type") == "video" for s in obj["streams"]) or not math.isfinite(duration) or duration <= 0:
            raise ValueError("未取得有效视频轨或时长")
        return duration
    except (OSError, KeyError, ValueError, subprocess.SubprocessError) as exc:
        notes.append(note("待核", "原片", str(exc), "核对可播放的原片及 ffprobe 路径，再测时长和证据上限。"))


def inspect(doc, duration, notes):
    rows, question_ids, instance_ids = [], Counter(), Counter()
    def problem(path, message, action):
        notes.append(note("需修改", path, message, action))

    def questions(group, path, dialogue=False):
        if not isinstance(group, list):
            problem(path, "应为题目数组。", "恢复原题列表。")
            return
        previous = set()
        for idx, q in enumerate(group):
            key = f"{path}[{idx}]"
            if not isinstance(q, dict):
                problem(key, "题目不是对象。", "补交该题的题干、答案与证据。")
                continue
            qid, prompt = q.get("question_id"), q.get("question_text")
            if text(qid):
                question_ids[qid] += 1
            else:
                problem(key, "缺有效题号。", "填写可追溯的唯一题号。")
            if not text(prompt):
                problem(key, "缺有效题干。", "填写对模型展示的完整问题。")
            if dialogue and "instances" in q:
                problem(key, "对话轮次含多时点实例，作答范围不清。", "按单轮依赖或独立多时点题整理。")
            if "query_time_sec" in q and "instances" not in q:
                problem(key, "截止时点放在普通题或对话轮次上。", "在多时点实例中明确实际传给模型的观看上限。")
            deps = q.get("depends_on_question_ids", [])
            if not isinstance(deps, list) or any(not text(x) or x not in previous for x in deps) or (deps and not dialogue):
                problem(key, "依赖不属于同组已出现的对话前轮。", "修订依赖，使指代能在已提供的历史中还原。")
            if text(qid):
                previous.add(qid)
            timed = "instances" in q
            instances = q.get("instances", [q])
            if not isinstance(instances, list) or not instances:
                problem(key, "作答实例列表无效或为空。", "补齐各时点的实例和参考答案。")
                continue
            last = None
            for j, inst in enumerate(instances):
                loc = f"{key}.instances[{j}]" if timed else key
                if not isinstance(inst, dict):
                    problem(loc, "实例不是对象。", "恢复本实例的字段。")
                    continue
                iid = inst.get("instance_id") if timed else qid
                cutoff = inst.get("query_time_sec")
                if text(iid):
                    instance_ids[iid] += 1
                else:
                    problem(loc, "缺有效实例编号。", "为本次作答分配唯一编号。")
                if timed and (not number(cutoff) or cutoff < 0 or (last is not None and cutoff <= last)):
                    problem(loc, "提问时点缺失、无效或未严格递增。", "核对同题各次作答的截止秒数及顺序。")
                if number(cutoff):
                    last = cutoff
                    if duration is not None and cutoff > duration:
                        problem(loc, "提问时点超出原片时长。", "调整时点或核对原片版本。")
                if not text(inst.get("answer_text")):
                    problem(loc, "缺实质参考答案。", "补齐可据原片核验的答案。")
                evidence = inst.get("evidence")
                if not isinstance(evidence, list) or not evidence:
                    problem(loc, "缺证据片段。", "补充能覆盖必答点的原片秒数。")
                else:
                    for k, ev in enumerate(evidence):
                        ep = f"{loc}.evidence[{k}]"
                        start, end = (ev.get("start_sec"), ev.get("end_sec")) if isinstance(ev, dict) else (None, None)
                        if not number(start) or not number(end) or not 0 <= start <= end:
                            problem(ep, "证据起止秒数无效。", "按原片从零开始填写有序的数值区间。")
                        elif (number(cutoff) and end > cutoff) or (duration is not None and end > duration):
                            problem(ep, f"证据 {start}–{end} 秒越过可观看范围。", "改用截止前已出现的证据，或修订题目与提问时刻。")
                rows.append(dict(key=loc, question=qid, instance=iid, prompt=prompt, cutoff=cutoff, dependencies=deps))

    questions(doc.get("questions", []), "questions")
    dialogues = doc.get("dialogues", [])
    if isinstance(dialogues, list):
        for n, turns in enumerate(dialogues):
            questions(turns, f"dialogues[{n}]", True)
    else:
        problem("dialogues", "对话分组无效。", "按对话组及轮次恢复题目。")
    for title, counts in (("题号", question_ids), ("作答实例编号", instance_ids)):
        for value, count in counts.items():
            if count > 1:
                problem(value, f"{title}重复 {count} 次。", "消除编号冲突并同步更新依赖。")
    if not rows:
        problem("题库", "没有可列入审查的作答实例。", "补交可读的题目或实例。")
    return rows


def template(binding, rows):
    return dict(binding=binding, reviews=[dict(key=r["key"], instance=r["instance"], prompt=r["prompt"],
                cutoff=r["cutoff"], dependencies=r["dependencies"], status="待核", independent_answer="",
                evidence=[], finding="", action="", prompt_check="") for r in rows])


def checked_review(item, row, binding, duration):
    key = row["key"]
    status = item.get("status")
    if status == "待核" and not text(item.get("finding")):
        return None
    if status not in ("可测", "需修改", "待核") or not text(item.get("finding")):
        raise ValueError(f"{key} 缺有效结论或核验说明")
    if status != "可测" and not text(item.get("action")):
        raise ValueError(f"{key} 须填写修改或补查办法")
    evidence = item.get("evidence")
    if not isinstance(evidence, list):
        raise ValueError(f"{key} 的 evidence 应为数组")
    if status == "可测" and (not binding["video_sha256"] or duration is None or
                           not text(item.get("independent_answer")) or not evidence):
        raise ValueError(f"{key} 判可测须有已确认原片、独立作答和原片证据")
    for ev in evidence:
        if not isinstance(ev, dict):
            raise ValueError(f"{key} 的观察记录缺少时间和事实")
        start, end = ev.get("start_sec"), ev.get("end_sec")
        if (not number(start) or not number(end) or not 0 <= start <= end or not text(ev.get("observation"))
                or (duration is not None and end > duration)
                or (status == "可测" and number(row["cutoff"]) and end > row["cutoff"])):
            raise ValueError(f"{key} 的观察时间越界或缺可定位事实")
    return item


def merge(path, binding, rows, notes, duration):
    obj = read_json(path)
    if not isinstance(obj, dict) or obj.get("binding") != binding or not isinstance(obj.get("reviews"), list):
        raise ValueError("观察记录与本次题库、原片指纹不符，或缺 reviews 列表")
    valid = {row["key"]: row for row in rows}
    reviews = {}
    seen = set()
    for item in obj["reviews"]:
        key = item.get("key") if isinstance(item, dict) else None
        if not text(key) or key not in valid or key in seen:
            notes.append(note("待核", str(key), "观察记录位置无效、已变动或重复。", "按本版模板保留唯一的观察记录。"))
            if text(key):
                reviews.pop(key, None)
            continue
        seen.add(key)
        try:
            reviews[key] = checked_review(item, valid[key], binding, duration)
        except ValueError as exc:
            notes.append(note("待核", key, str(exc), "核对该实例的观察、截止时点与修改建议。"))
    return reviews


def clean(value):
    value = html.escape(" ".join(str(value).splitlines()), quote=False)
    for char in ("\\", "[", "]", "*", "_", "`", "|", "#"):
        value = value.replace(char, "\\" + char)
    return value


def render(report):
    lines = ["# Gemini 测试前题目质检报告", "", f"**本轮结论　{report['status']}**", "",
             f"输入　{clean(report['source'])}", f"视频编号　{clean(report['video_id'] or '未取得')}",
             f"实测时长　{report['duration'] if report['duration'] is not None else '待核'} 秒",
             "", f"题库 SHA-256　{report['binding']['questions_sha256'] or '未取得'}",
             "", f"原片 SHA-256　{report['binding']['video_sha256'] or '未取得'}", "",
             f"可识别作答实例 {len(report['items'])} 个。可测 {report['counts']['可测']} 个，"
             f"需修改 {report['counts']['需修改']} 个，待核 {report['counts']['待核']} 个。",
             "", "本报告覆盖题库静态检查与已记录的原片核验。本轮 Gemini 调用次数为 0。"]
    if report["notes"]:
        lines += ["", "## 问题和待核事项", ""]
        for n in report["notes"]:
            lines.append(f"- **{n['status']}**　{clean(n['location'])}　{clean(n['finding'])}　{clean(n['action'])}")
    lines += ["", "## 逐实例结果"]
    for row in report["items"]:
        review = row["review"]
        lines += ["", f"### {clean(row['instance'] or row['key'])} · {row['status']}", "",
                  f"位置　{clean(row['key'])}　｜　观看范围　"
                  + (f"截至 {clean(row['cutoff'])} 秒" if row["cutoff"] is not None else "整片或见题面限定"),
                  "", clean(row["prompt"] or "题干缺失")]
        if review:
            if text(review.get("independent_answer")):
                lines += ["", "独立作答　" + clean(review["independent_answer"])]
            lines += ["", "核验依据　" + clean(review["finding"])]
            for ev in review["evidence"]:
                lines += [f"- {ev['start_sec']}–{ev['end_sec']} 秒　{clean(ev['observation'])}"]
            if text(review.get("prompt_check")):
                lines += ["", "Gemini 测试输入核对　" + clean(review["prompt_check"])]
            if text(review.get("action")):
                lines += ["", "后续处理　" + clean(review["action"])]
        else:
            lines += ["", "原片作答、金标及证据支持度尚待逐项核验。"]
        for n in row["issues"]:
            lines += ["", f"{n['status']}　{clean(n['finding'])}　{clean(n['action'])}"]
    if not report["items"]:
        lines += ["", "本轮未取得可核验的实例。输入无法完整读取时，原题库的实例总数未知。恢复上列材料后重新检查。"]
    return "\n".join(lines) + "\n"


def write_atomic(path, data):
    with tempfile.NamedTemporaryFile(dir=path.parent, mode="w", encoding="utf-8", delete=False) as f:
        temp = Path(f.name)
        try:
            f.write(data)
            f.close()
            os.replace(temp, path)
        finally:
            temp.unlink(missing_ok=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path, help="单视频题包 ZIP、questions.json 或素材目录")
    parser.add_argument("--video", type=Path, help="单独提供的对应原片")
    parser.add_argument("--out", required=True, type=Path, help="本视频本版本的报告目录")
    parser.add_argument("--reviews", type=Path, help="已填写的逐实例观察记录 JSON")
    args = parser.parse_args()
    files = [args.out / name for name in ("preflight-report.md", "preflight-result.json", "review-template.json")]
    if any(p.resolve() == dest.resolve() for p in (args.source, args.video, args.reviews) if p for dest in files):
        parser.error("请为原件、填写后的观察记录和报告分别选择路径")
    notes, rows, reviews = [], [], {}
    binding = dict(questions_sha256=None, video_sha256=None)
    duration, vid = None, None
    try:
        with inputs(args.source, args.video, notes) as (questions, video):
            if video and video.is_file():
                try:
                    binding["video_sha256"] = hash_file(video)
                    duration = probe(video, notes)
                except OSError as exc:
                    notes.append(note("待核", "原片", str(exc), "恢复读取后核对原片。"))
            else:
                notes.append(note("待核", "原片", "未取得与题库配套的视频。", "补交同版本原片，再核对答案和证据。"))
            if not questions or not questions.is_file():
                raise ValueError("未取得可读题库")
            raw = questions.read_bytes()
            binding["questions_sha256"] = hashlib.sha256(raw).hexdigest()
            doc = json.loads(raw.decode("utf-8-sig"), object_pairs_hook=unique)
            if not isinstance(doc, dict):
                raise ValueError("题库顶层须为 JSON 对象")
            json.dumps(doc, ensure_ascii=False, allow_nan=False).encode("utf-8")
            vid = doc.get("video_id")
            declared = doc.get("duration_sec")
            if number(declared) and duration is not None and not (duration - 0.1 <= declared <= duration + 0.1):
                notes.append(note("待核", "原片版本", f"题库申报 {declared} 秒，实测 {duration} 秒。", "确认测试所用视频、剪辑和时间基准。"))
            rows = inspect(doc, duration, notes)
    except (BadZipFile, OSError, EOFError, RuntimeError, ValueError, RecursionError) as exc:
        notes.append(note("待核", "输入文件", str(exc), "恢复可读的单视频题库与原片后复核。"))
    if args.reviews:
        try:
            reviews = merge(args.reviews, binding, rows, notes, duration)
        except (OSError, ValueError, RecursionError) as exc:
            notes.append(note("待核", "观察记录", str(exc), "核对记录的指纹、位置和字段后重新汇总。"))
    counts = {"可测": 0, "需修改": 0, "待核": 0}
    for r in rows:
        review = reviews.get(r["key"])
        locations = [r["key"]]
        if ".instances[" in r["key"]:
            locations.append(r["key"].split(".instances[")[0])
        hits = [n for n in notes if n["location"] in locations or n["location"] in (r["question"], r["instance"])
                or n["location"].startswith(r["key"] + ".evidence[")]
        status = review["status"] if review else "待核"
        if any(n["status"] == "需修改" for n in hits):
            status = "需修改"
        r.update(status=status, review=review, issues=hits)
        counts[status] += 1
    if counts["需修改"] or any(n["status"] == "需修改" for n in notes):
        status = "建议修改后测试"
    elif not rows or counts["待核"] or notes:
        status = "部分待核"
    else:
        status = "题目可进入测试"
    report = dict(source=args.source.name, video_id=vid, binding=binding, duration=duration,
                  status=status, counts=counts, items=rows, notes=notes)
    args.out.mkdir(parents=True, exist_ok=True)
    write_atomic(files[0], render(report))
    for dest, obj in ((files[1], report), (files[2], template(binding, rows))):
        write_atomic(dest, json.dumps(obj, ensure_ascii=False, indent=2) + "\n")
    print(files[0].resolve())


if __name__ == "__main__":
    main()
