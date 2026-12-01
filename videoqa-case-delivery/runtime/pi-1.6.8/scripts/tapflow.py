#!/usr/bin/env python3
"""Render the project's binary quality decision and the arguments to TapFlow finish."""
from __future__ import annotations

import argparse
from contextlib import contextmanager
import hashlib
import html
import json
import os
from pathlib import Path
import sys
import tempfile

from audit import (build_inventory, complete_report, digest, encoded, inventory, is_text,
                   read_decisions, validate_decision)
from mounted import mounted_inventory, mounted_payload
from submission import RULE_VERSION, SubmissionError, validate_payload, validate_submission
from visual_language import checked_review, language_input


LABELS = {"correct": "完整且正确", "missing": "缺参考答案", "incorrect": "有确定错项",
          "incomplete": "漏答必答项", "ambiguous": "题意允许不同答案且参考无法覆盖",
          "unverified": "交付材料不足以核实参考答案", "invalid_question": "题面有误或无法作答",
          "invalid_evidence": "参考证据片段不支持必答点"}
BUSINESS = {"aproved": ("passed", "通过"), "unproved": ("not_passed", "退修"),
            "failed": ("unknown", "运行失败")}


def pairs(value, names, field, minimum=1):
    if not isinstance(value, list) or len(value) < minimum:
        raise ValueError(f"{field} 至少需要 {minimum} 条记录")
    for row in value:
        if not isinstance(row, dict) or not all(is_text(row.get(name)) for name in names):
            raise ValueError(f"{field} 每条须填写 {' 和 '.join(names)}")
    return [{name: row[name].strip() for name in names} for row in value]


def binary_decision(row, entry):
    decision = validate_decision(row, entry)
    status = decision["status"]
    if status in {"ambiguous", "unverified"}:
        decision["verification_attempts"] = pairs(entry.get("verification_attempts"),
                                                  ("locator", "observation"), "verification_attempts")
        if not is_text(entry.get("rework")):
            raise ValueError("须说明哪些题面或原始材料需要返修，以使参考答案可核验")
    if status == "ambiguous":
        readings = pairs(entry.get("interpretations"), ("reading", "answer"), "interpretations", 2)
        if min(len({r[k].casefold() for r in readings}) for k in ("reading", "answer")) < 2:
            raise ValueError("须列出至少两种能导出不同结论的读法")
        decision["interpretations"] = readings
    if is_text(entry.get("rework")):
        decision["rework"] = entry["rework"].strip()
    return decision


def input_identity(manifest):
    if manifest is None:
        return None
    if "submission" in manifest:
        return manifest["submission"]["sha256"]
    # Stable across retries in different workdirs, including paired gold and original videos.
    sources = sorted((s["sha256"], s.get("gold_sha256") or "") for s in manifest["sources"])
    videos = sorted(v["sha256"] for v in manifest["media"].values())
    return hashlib.sha256(encoded([sources, videos]).encode("utf-8")).hexdigest()


def report_base(args, manifest, business, complete, fingerprint=None, counts=None):
    fingerprint = fingerprint or input_identity(manifest)
    submission = (manifest or {}).get("submission", {})
    counts = counts or submission
    outcome, _ = BUSINESS[business]
    return {"schemaVersion": "1.0", "ruleVersion": RULE_VERSION,
            "inputVersion": args.input_version or submission.get("inputVersion") or fingerprint,
            "inputFingerprint": fingerprint, "inputKind": submission.get("inputKind"),
            "archiveCheck": submission.get("archiveCheck"),
            "platformInput": submission.get("platformInput"),
            "questionRecordCount": counts.get("question_record_count"),
            "answerableInstanceCount": counts.get("question_count"),
            "runWorkdir": str(args.work.resolve()), "checkStatus": "complete" if complete else "partial",
            "score": None, "outcome": outcome, "autoQcResult": business, "summary": ""}


def check_titles(report):
    content = report["contentCheck"]
    if content == "complete":
        content = "passed" if report["autoQcResult"] == "aproved" else "rejected"
    labels = {"passed": "检查后无问题", "rejected": "发现问题", "skipped": "未检查",
              "not_started": "未检查", "incomplete": "未完成"}
    return {"format": f"格式检查：{labels[report['formatCheck']]}",
            "language": f"英文检查：{labels[report['languageCheck']]}",
            "content": f"正确性检查：{labels[content]}"}


def with_summary(report, detail):
    lines = []
    for stage, title in check_titles(report).items():
        lines.append(title)
        if stage == "language" and report.get("languageReview"):
            lines.append(report["languageReview"]["summary"])
        if report["stage"] == stage:
            lines.append(" ".join(detail.splitlines()))
    report["summary"] = "\n".join(lines)
    return report


def evidence_record(item):
    # Every final item has an explicit binary verdict. status only identifies the reason.
    status = item["status"]
    item["autoQcResult"] = "aproved" if status == "correct" else "unproved"
    item["reasonLabel"] = LABELS[status]
    if status != "correct" and not item.get("rework"):
        if status == "missing":
            item["rework"] = "为该实例补交能回答题面的参考答案。"
        elif status == "incorrect":
            item["rework"] = "按所列反证修正参考答案中的错项。"
        elif status == "incomplete":
            item["rework"] = "补齐核验发现中列出的必答项。"
        elif status == "invalid_question":
            item["rework"] = "根据原片和所列问题修订题干，使问题可作答。"
        elif status == "invalid_evidence":
            item["rework"] = "替换或补齐能直接支撑所列必答点的参考证据片段。"


def item_label(item):
    label = item.get("question_id") or item["path"]
    context = item.get("context", {})
    if "instance_id" in context and "query_time_sec" in context:
        return f"{label} / {context['instance_id']}（提问时刻 {context['query_time_sec']} 秒）"
    return label


def submission_archive(path):
    if not path.exists():
        raise FileNotFoundError(f"本轮提交材料未挂载：{path}")
    if path.is_file():
        paths = [path]
    elif path.is_dir():
        # Only pass the mounted submission directory, not a broader project workspace.
        paths = []
        def onerror(exc):
            raise exc
        for folder, dirs, names in os.walk(path, onerror=onerror):
            dirs[:] = [d for d in dirs if d != "__MACOSX"]
            paths.extend(Path(folder) / n for n in names if n != ".DS_Store")
        if not paths:
            raise FileNotFoundError(f"本轮挂载目录中没有提交材料：{path}")
    else:
        raise OSError(f"不能读取本轮输入：{path}")
    archives = [p for p in paths if p.suffix.lower() == ".zip"]
    if len(archives) != 1:
        raise SubmissionError([{"location": path.name, "message":
                                f"每次应提交一个 ZIP 题包，实际找到 {len(archives)} 个。"}])
    return archives[0]


def format_rejection(args, issues, fingerprint, counts=None):
    first = issues[0]
    message = (f"整包退修。共发现 {len(issues)} 项格式问题，"
               f"例如 {first['location']}：{first['message']}。请修正后重新提交。")
    report = report_base(args, None, "unproved", True, fingerprint, counts=counts)
    report.update(stage="format", formatCheck="rejected", languageCheck="skipped", contentCheck="skipped",
                  formatIssues=issues, issues=[i["location"] for i in issues],
                  sources=[], media={}, items=[], coverage=None)
    return with_summary(report, message)


def prepare(args):
    # Each attempt owns its directory. The inventory published last is the ready marker.
    if args.work.exists():
        raise ValueError(f"工作目录已存在 {args.work}，请使用本轮新的工作目录")
    fingerprint = None
    validated = False
    input_record = {}
    try:
        args.work.mkdir(parents=True, exist_ok=False)
        mounted = args.archive.is_dir() and (
            args.files_manifest.exists() or args.task_context.exists()
            or not any(path.suffix.lower() == ".zip" for path in args.archive.rglob("*") if path.is_file()))
        if mounted:
            input_record = {"inputKind": "platform_directory", "archiveCheck": "not_available_platform_unpacked"}
            binding, fingerprint, files, directories = mounted_inventory(
                args.archive, args.files_manifest, args.task_context, args.input_version)
            input_record.update(platformInput=binding, inputVersion=binding["inputVersion"])
            source = mounted_payload(files, directories)
            with tempfile.TemporaryDirectory(prefix="videoqa-probe-") as temporary:
                details = validate_payload(source, Path(temporary))
            after, after_fingerprint, _, _ = mounted_inventory(
                args.archive, args.files_manifest, args.task_context, args.input_version)
            if after != binding or after_fingerprint != fingerprint:
                raise OSError("格式校验期间平台输入变动，请重新读取本轮提交版本。")
        else:
            archive = submission_archive(args.archive)
            source = args.work / "source"
            input_record = {"inputKind": "archive", "archiveCheck": "verified", "archive": str(archive.resolve()),
                            "inputVersion": args.input_version}
            stat_before = archive.stat()
            fingerprint = digest(archive)
            details = validate_submission(archive, source)
            stat_after = archive.stat()
            if ((stat_before.st_dev, stat_before.st_ino, stat_before.st_size, stat_before.st_mtime_ns) !=
                    (stat_after.st_dev, stat_after.st_ino, stat_after.st_size, stat_after.st_mtime_ns)):
                raise OSError("格式校验期间题包变动，请重新读取本轮提交版本")
        validated = True
        gate = {"status": "passed", "ruleVersion": RULE_VERSION, **input_record,
                "sourceRoot": str(source.resolve()), "sha256": fingerprint, **details}
        with tempfile.TemporaryDirectory(dir=args.work) as folder:
            stage = Path(folder)
            summary = build_inventory([source / "questions.json"], stage,
                                      video_path=source / "video.mp4", submission=gate)
            for name in ("queue.jsonl", "decisions.jsonl", "inventory.json"):
                os.replace(stage / name, args.work / name)
        return {"next": "review_language", "formatCheck": "passed", "work": str(args.work),
                "inputKind": gate["inputKind"], "archiveCheck": gate["archiveCheck"],
                "questionRecordCount": details["question_record_count"],
                "answerableInstanceCount": summary["total"], "questionCount": summary["total"]}
    except SubmissionError as exc:
        report = format_rejection(args, exc.issues, fingerprint, exc.counts)
    except Exception as exc:
        # Only the validator's explicit rejection is attributable to supplier data.
        reason = str(exc) or type(exc).__name__
        message = f"自动核验运行失败。{reason}。本轮未完成题目内容检查。"
        report = report_base(args, None, "failed", False, fingerprint)
        remaining = ["画面英文检查", "题目内容核验"]
        report.update(stage="language" if validated else "format",
                      formatCheck="passed" if validated else "incomplete",
                      languageCheck="incomplete" if validated else "not_started", contentCheck="not_started",
                      failureReason=reason, unchecked=remaining if validated else ["输入绑定及文件格式", *remaining],
                      diagnosticNotes=[], recordedItems=[], sources=[], media={})
        report = with_summary(report, message)
    report.update({key: value for key, value in input_record.items()
                   if key in ("inputKind", "archiveCheck", "platformInput", "inputVersion") and value is not None})
    if not validated and report.get("archiveCheck") == "verified":
        report["archiveCheck"] = "rejected" if report["formatCheck"] == "rejected" else "incomplete"
    return publish(args.reports, report)


def verified_inventory(args):
    manifest, rows = inventory(args.work)
    gate = manifest.get("submission")
    source = Path(gate.get("sourceRoot", str(args.work / "source"))) if isinstance(gate, dict) else args.work / "source"
    if (not isinstance(gate, dict) or gate.get("status") != "passed" or
            gate.get("ruleVersion") != RULE_VERSION or not is_text(gate.get("sha256")) or
            gate.get("question_count") != len(rows) or
            gate.get("question_record_count") != len({r["question_id"] for r in rows}) or
            [s["file"] for s in manifest["sources"]] != [str(source / "questions.json")] or
            set(manifest["media"]) != {str(source / "video.mp4")}):
        raise ValueError("未取得本轮文件与标注格式通过的清单，请先用 prepare 校验本轮输入")
    if args.input_version and gate["inputVersion"] and args.input_version != gate["inputVersion"]:
        raise ValueError("输入版本与本轮格式校验不一致，请检查提交版本")
    if gate.get("inputKind", "archive") == "platform_directory":
        binding = gate["platformInput"]
        current, fingerprint, files, directories = mounted_inventory(
            Path(binding["root"]), Path(binding["manifestPath"]), Path(binding["taskContextPath"]), gate["inputVersion"])
        if (current != binding or fingerprint != gate["sha256"] or mounted_payload(files, directories) != source
                or gate.get("archiveCheck") != "not_available_platform_unpacked"):
            raise ValueError("本轮平台输入或版本绑定已变动，请重新 prepare。")
    elif gate.get("inputKind", "archive") == "archive":
        if digest(Path(gate["archive"])) != gate["sha256"]:
            raise ValueError("提交的 ZIP 已变动，请用 prepare 对新版本重新校验")
    else:
        raise ValueError("无法识别本轮输入核验方式。")
    if (digest(source / "questions.json") != manifest["sources"][0]["sha256"] or
            digest(source / "video.mp4") != manifest["media"][str(source / "video.mp4")]["sha256"]):
        raise ValueError("本轮题源或原片已变动，请对新版本重新校验")
    return manifest, rows


def language_rejection(args, manifest, review):
    issues = review["issues"]
    first = issues[0]
    message = f"整包退修。{first['location']}：{first['reason'][:220]}"
    report = report_base(args, manifest, "unproved", True)
    report.update(stage="language", formatCheck="passed", formatIssues=[], languageCheck="rejected",
                  languageReview=review, contentCheck="skipped", issues=[i["location"] for i in issues],
                  items=[], coverage=None, sources=manifest["sources"], media=manifest["media"], unchecked=[])
    return with_summary(report, message)


def finalize(args):
    manifest, rows = verified_inventory(args)
    language = checked_review(args.work, language_input(manifest))
    if language["status"] == "rejected":
        return language_rejection(args, manifest, language)
    done = read_decisions(args.work, rows, binary_decision)
    audited = complete_report(manifest, rows, done)
    summary = audited["summary"]
    summary["question_record_count"] = manifest["submission"]["question_record_count"]
    for item in audited["items"]:
        evidence_record(item)
    business = "aproved" if summary["all_verified_correct"] else "unproved"
    counts = summary["by_status"]
    failures = "、".join(f"{LABELS[key]} {counts[key]} 项" for key in LABELS
                        if key != "correct" and counts[key])
    message = (f"已完成 {summary['question_record_count']} 道题、"
               f"{summary['total']} 个可作答实例的核验。已有参考 {summary['provided']} 项，"
               f"缺参考 {summary['missing']} 项。整包{BUSINESS[business][1]}。")
    if failures:
        message += f"退修原因包括{failures}。"
        example = next(i for i in audited["items"] if i["status"] != "correct")
        message += f"例题 {item_label(example)} 的记录为「{example['finding'][:180]}」。"
    else:
        message += "全部必答点均有依据且参考完整。"
    message += f"逐题证据与依据见 {args.reports / 'qc-report.md'} 和 {args.reports / 'qc-result.json'}。"
    report = report_base(args, manifest, business, True)
    report.update(stage="content", formatCheck="passed", formatIssues=[], languageCheck="passed",
                  languageReview=language, contentCheck="complete",
                  sources=audited["sources"], media=audited["media"], coverage=summary,
                  items=audited["items"], issues=[i["key"] for i in audited["items"]
                                                   if i["autoQcResult"] == "unproved"],
                  unchecked=[])
    return with_summary(report, message)


def partial_decisions(work, rows):
    """Preserve individually valid records in an interrupted audit without issuing item verdicts."""
    indexed = {r["key"]: r for r in rows}
    done, warnings, seen = {}, [], set()
    try:
        with (work / "decisions.jsonl").open(encoding="utf-8-sig") as f:
            for number, line in enumerate(f, 1):
                if not line.strip():
                    continue
                try:
                    entry = json.loads(line)
                    if not isinstance(entry, dict) or not is_text(entry.get("key")):
                        raise ValueError("缺少实例 key")
                    key = entry["key"]
                    if key in seen:
                        done.pop(key, None)
                        raise ValueError("重复记录，无法核对唯一结论")
                    if key not in indexed:
                        raise ValueError("记录不属于本轮清单")
                    seen.add(key)
                    row = indexed[key]
                    if not row["has_reference"] and not any(is_text(v) for v in row["reference_fields"].values()):
                        raise ValueError("清单未提供参考答案")
                    done[key] = {"key": key, "source": row["source"], "question_id": row["question_id"],
                                 "path": row["path"], "context": row["context"], **binary_decision(row, entry)}
                except (ValueError, KeyError, TypeError) as exc:
                    warnings.append(f"decision 第 {number} 行无法核实：{exc}")
    except (OSError, UnicodeError) as exc:
        warnings.append(f"当轮决策日志无法完整读取：{exc}")
    return done, warnings


def failure(args):
    if not is_text(args.reason) or not all(is_text(scope) for scope in args.unchecked):
        raise ValueError("请写明阻断检查的技术故障和未完成的必检范围")
    manifest, rows, notes = None, [], []
    try:
        manifest, rows = verified_inventory(args)
    except (ValueError, OSError, KeyError, TypeError) as exc:
        notes.append(f"当轮清单未建立或无法校验：{exc}")
    language = None
    if manifest is not None:
        try:
            language = checked_review(args.work, language_input(manifest))
        except (ValueError, OSError, KeyError, TypeError) as exc:
            notes.append(f"本轮画面英文检查未完成：{exc}")
    passed_language = language is not None and language["status"] == "passed"
    done = {}
    if passed_language:
        done, warnings = partial_decisions(args.work, rows)
        notes.extend(warnings)
    recorded = list(done.values())
    unprocessed = [{"key": r["key"], "question_id": r["question_id"], "source": r["source"], "path": r["path"],
                    "context": r["context"]}
                   for r in rows if r["key"] not in done]
    message = f"自动核验运行失败。阻断原因为「{args.reason.strip()}」。"
    if manifest is None:
        message += "题源清单尚未核实，实例总数未知。"
    else:
        message += f"当轮清单有 {len(rows)} 个实例，已记录 {len(done)} 项局部核验。"
    message += (f"未完成的必检范围包括{'、'.join(args.unchecked)}。由平台按失败策略处理。"
                f"记录见 {args.reports / 'qc-report.md'} 和 {args.reports / 'qc-result.json'}。")
    report = report_base(args, manifest, "failed", False)
    passed_format = manifest is not None
    stage = "content" if passed_language else ("language" if passed_format else "format")
    language_status = language["status"] if language else ("incomplete" if passed_format else "not_started")
    report.update(stage=stage, formatCheck="passed" if passed_format else "incomplete",
                  languageCheck=language_status, languageReview=language,
                  contentCheck="incomplete" if passed_language else "not_started",
                  sources=manifest["sources"] if manifest else [], media=manifest["media"] if manifest else {},
                  failureReason=args.reason.strip(), unchecked=args.unchecked, uncheckedItems=unprocessed,
                  progress={"inventoried": len(rows) if manifest else None, "recorded": len(done),
                            "initialCoverage": manifest["coverage"] if manifest else None},
                  recordedItems=recorded, diagnosticNotes=notes)
    return with_summary(report, message)


def plain(value):
    # Quote user-provided text without turning fragments into headings, tables or embedded HTML.
    text = html.escape(" ".join(str(value).splitlines()).strip(), quote=False)
    for character in ("\\", "*", "_", "[", "]", "`", "#", "|"):
        text = text.replace(character, "\\" + character)
    return text


def interruption(report):
    lines = ["", f"故障：{plain(report['failureReason'])}", "", "未完成范围："]
    lines.extend(f"- {plain(x)}" for x in report["unchecked"])
    if report["diagnosticNotes"]:
        lines += ["", "诊断："] + [f"- {plain(x)}" for x in report["diagnosticNotes"]]
    return lines


def markdown(report):
    result = report["autoQcResult"]
    titles = check_titles(report)
    out = ["# 视频题包 AI 质检报告", "", f"**本轮结论：{BUSINESS[result][1]}**",
           "", f"规则版本：{RULE_VERSION}。输入版本：{plain(report['inputVersion'] or '未取得')}。"]
    if report.get("inputKind") == "platform_directory":
        out += ["", "输入方式：平台解包目录。原始 ZIP 未挂载，未复验原始压缩容器；"
                "输入依据为平台任务版本、完整文件清单、文件大小及 SHA256。"]
    elif report.get("inputKind") == "archive":
        out += ["", f"输入方式：原始 ZIP。容器检查状态：{plain(report.get('archiveCheck'))}。"]
    out += ["", f"## {titles['format']}"]
    if report.get("formatIssues"):
        out.append("")
        out.extend(f"- {plain(i['location'])}：{plain(i['message'])}" for i in report["formatIssues"])
        out += ["", "修正上述问题后请重新提交整包。"]
    if result == "failed" and report["stage"] == "format":
        out.extend(interruption(report))
    out += ["", f"## {titles['language']}"]
    if report.get("languageReview"):
        review = report["languageReview"]
        out += ["", plain(review["summary"])]
        out.extend(f"- {plain(i['location'])}：{plain(i['reason'])}" for i in review["issues"])
    if result == "failed" and report["stage"] == "language":
        out.extend(interruption(report))
    out += ["", f"## {titles['content']}"]
    if result == "failed":
        if report["stage"] == "content":
            out.extend(interruption(report))
        items = report["recordedItems"]
        if items:
            out += ["", "以下为中断前的局部检查记录，本次运行未形成整包质量判定。"]
    else:
        items = report["items"]
        if report.get("coverage"):
            coverage = report["coverage"]
            out += ["", f"已核验 {coverage['question_record_count']} 道题、{coverage['total']} 个可作答实例。"
                    f"已有参考 {coverage['provided']} 项，缺参考 {coverage['missing']} 项。"]
    source_names = {s["id"]: s["file"] for s in report["sources"]}
    for item in items:
        status = item["status"]
        heading = LABELS[status]
        if result != "failed":
            heading = BUSINESS[item["autoQcResult"]][1] + " · " + heading
        out += ["", f"### {plain(item_label(item))} · {heading}", "",
                f"题源：{plain(source_names.get(item['source'],item['source']))} · {plain(item['path'])}。", "",
                plain(item["finding"])]
        for ev in item["evidence"]:
            time = f"（原片 {ev['start_sec']}–{ev['end_sec']} 秒）" if "start_sec" in ev and "end_sec" in ev else ""
            out.append(f"- 证据：{plain(ev['locator'])}{time}。{plain(ev['observation'])}")
        for ev in item.get("verification_attempts", []):
            out.append(f"- 补查：{plain(ev['locator'])}。{plain(ev['observation'])}")
        for reading in item.get("interpretations", []):
            out.append(f"- 读法：{plain(reading['reading'])}。对应答案：{plain(reading['answer'])}")
        if item.get("rework"):
            out += ["", f"返修要求：{plain(item['rework'])}"]
    return "\n".join(out) + "\n"


@contextmanager
def publish_lock(directory):
    # TapFlow mounts a per-execution reports directory. Also serialize overlapping local rerenders.
    if os.name == "nt":
        import msvcrt
        with (directory / ".videoqa-publish.lock").open("a+b") as lock:
            lock.seek(0)
            msvcrt.locking(lock.fileno(), msvcrt.LK_LOCK, 1)
            try:
                yield
            finally:
                lock.seek(0)
                msvcrt.locking(lock.fileno(), msvcrt.LK_UNLCK, 1)
        return
    import fcntl
    with (directory / ".videoqa-publish.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield


def publish(directory, report):
    directory.mkdir(parents=True, exist_ok=True)
    md_name, json_name = "qc-report.md", "qc-result.json"
    with tempfile.TemporaryDirectory(prefix=".videoqa-qc-", dir=directory) as temp:
        stage = Path(temp)
        (stage / md_name).write_text(markdown(report), encoding="utf-8")
        (stage / json_name).write_text(encoded(report, 2) + "\n", encoding="utf-8")
        with publish_lock(directory):
            # JSON is the commit record. If publishing is interrupted, an old JSON result
            # must never remain paired with a different attempt's Markdown.
            (directory / json_name).unlink(missing_ok=True)
            os.replace(stage / md_name, directory / md_name)
            os.replace(stage / json_name, directory / json_name)
    return {key: report[key] for key in ("outcome", "autoQcResult", "summary")}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    for command in ("prepare", "language-input", "language", "finalize", "failed"):
        p = commands.add_parser(command)
        p.add_argument("--work", type=Path, required=True, help="本轮专属工作目录，prepare 时必须是新路径")
        p.add_argument("--reports", type=Path, default=Path("/reports"), help="本轮报告目录")
        p.add_argument("--input-version", help="平台提供的正式输入版本 ID；已清点时可省略，按内容计算指纹")
        if command == "prepare":
            p.add_argument("archive", type=Path, help="供应商 ZIP 或本次提交的挂载目录")
            p.add_argument("--files-manifest", type=Path, default=Path("/context/files.json"),
                           help="平台生成的完整文件清单；目录输入必须核验")
            p.add_argument("--task-context", type=Path, default=Path("/context/task.json"),
                           help="平台任务上下文，绑定项目、任务、输入版本与挂载路径")
        elif command == "failed":
            p.add_argument("--reason", required=True, help="阻断必检任务的技术故障")
            p.add_argument("--unchecked", action="append", required=True, help="尚未完成的范围，可重复")
    args = parser.parse_args()
    args.reports = args.reports.resolve()
    args.work = args.work.resolve()
    try:
        if args.command == "prepare":
            output = prepare(args)
        elif args.command in ("language-input", "language"):
            manifest, _ = verified_inventory(args)
            plan = language_input(manifest)
            if args.command == "language-input":
                output = plan
            else:
                review = checked_review(args.work, plan)
                if review["status"] == "passed":
                    output = {"next": "review_questions", "languageCheck": "passed"}
                else:
                    output = publish(args.reports, language_rejection(args, manifest, review))
        else:
            report = finalize(args) if args.command == "finalize" else failure(args)
            output = publish(args.reports, report)
        print(encoded(output))
    except (OSError, ValueError, KeyError, TypeError) as exc:
        print(f"本轮结果未提交：{exc}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
