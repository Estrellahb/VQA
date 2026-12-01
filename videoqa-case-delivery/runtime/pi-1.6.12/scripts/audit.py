#!/usr/bin/env python3
"""Inventory answerable units, expose question-only views and assemble checked decisions."""
from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import sys
import tempfile
import zipfile
from collections import Counter
from pathlib import Path

from intake import load_items
from sources import paired_gold, select_video, source_files, unpack
from submission import RULE_VERSION
from visual_language import checked_review, language_input

STATUSES = ("correct", "incorrect", "incomplete", "ambiguous", "unverified",
            "invalid_question", "invalid_evidence")
MEDIA_EVIDENCE = {"frame", "subtitle"}
KINDS = MEDIA_EVIDENCE | {"calculation", "source_text", "annotation"}


def encoded(obj, indent=None):
    return json.dumps(obj, ensure_ascii=False, allow_nan=False, indent=indent)


def put_json(path, obj):
    with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent,
                                     prefix=".audit-", delete=False) as f:
        tmp = Path(f.name)
    try:
        tmp.write_text(encoded(obj, 2) + "\n", encoding="utf-8")
        os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)


def digest(path):
    h = hashlib.sha256()
    with path.open("rb") as f:
        for block in iter(lambda: f.read(1 << 20), b""):
            h.update(block)
    return h.hexdigest()


def json_lines(path):
    with path.open(encoding="utf-8-sig") as f:
        for number, line in enumerate(f, 1):
            if line.strip():
                try:
                    row = json.loads(line)
                    if not isinstance(row, dict):
                        raise ValueError("每行必须为 JSON 对象")
                    yield row
                except ValueError as exc:
                    raise ValueError(f"{path.name} 第 {number} 行：{exc}") from exc


def coverage(rows):
    present = sum(r["has_reference"] for r in rows)
    return {"total": len(rows), "provided": present, "missing": len(rows) - present}


def build_inventory(inputs, stage, gold_path=None, video_path=None, submission=None):
    """Build the review queue in a private directory; callers publish it when complete."""
    sources = source_files(inputs)
    if len(sources) != 1 and (gold_path or video_path):
        raise ValueError("--gold 与 --video 只用于单一标注文件，多个素材请按目录布局匹配")
    collection, descriptions, media_meta = [], [], {}
    for i, source in enumerate(sources, 1):
        gold = gold_path.resolve() if gold_path else paired_gold(source)
        measured = submission["duration_sec"] if submission is not None else None
        units = load_items(source, gold, measured_duration_sec=measured)
        if not units:
            raise ValueError(f"{source} 没有可作答实例，请核对输入")
        paths = [r["path"] for r in units]
        if len(paths) != len(set(paths)):
            raise ValueError(f"{source} 中出现重复实例路径")
        src_hash = digest(source)
        gold_hash = digest(gold) if gold else None
        sid = f"S{i:03d}"
        descriptions.append({"id": sid, "file": str(source), "sha256": src_hash,
                             "gold_file": str(gold) if gold else None, "gold_sha256": gold_hash,
                             **coverage(units)})
        resolution_cache = {}
        for row in units:
            ctx = row["context"]
            selector = (ctx.get("video_file"), ctx.get("video_id"))
            if selector not in resolution_cache:
                resolution_cache[selector] = select_video(source, ctx, video_path)
            chosen, reason = resolution_cache[selector]
            video = str(chosen) if chosen else None
            if chosen and video not in media_meta:
                media_meta[video] = {"size": chosen.stat().st_size, "sha256": digest(chosen)}
            if chosen and not media_meta[video]["size"]:
                reason = "原片是零字节占位文件"
                video = None
            version = hashlib.sha256((src_hash + (gold_hash or "") +
                                      (media_meta[video]["sha256"] if video else "")).encode()).hexdigest()[:12]
            collection.append({**row, "source": sid, "key": f"{sid}-{version}:{row['path']}",
                               "video": video, "video_resolution": reason})
    summary = coverage(collection)
    if submission is not None and summary["total"] != submission["question_count"]:
        raise ValueError("格式校验与内容清单题数不同，需重新建立本轮清单")
    queue = stage / "queue.jsonl"
    with queue.open("w", encoding="utf-8") as f:
        for row in collection:
            f.write(encoded(row) + "\n")
    manifest = {"format_version": 1, "coverage": summary, "sources": descriptions,
                "media": media_meta, "queue_sha256": digest(queue)}
    if submission is not None:
        manifest["submission"] = submission
    put_json(stage / "inventory.json", manifest)
    (stage / "decisions.jsonl").touch()
    return {**summary, "source_files": len(sources)}


def scan(args):
    if args.work.exists():
        raise ValueError(f"工作目录已存在 {args.work}，请选一个新目录")
    args.work.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=args.work.parent) as temp:
        stage = Path(temp) / "audit"
        stage.mkdir()
        summary = build_inventory(args.inputs, stage, args.gold, args.video)
        stage.rename(args.work)
    print(encoded({"work": str(args.work), **summary}))


def inventory(work):
    manifest = json.loads((work / "inventory.json").read_text(encoding="utf-8"))
    queue = work / "queue.jsonl"
    if not isinstance(manifest, dict) or manifest.get("format_version") != 1:
        raise ValueError("无法识别本轮清单格式")
    sources, media = manifest.get("sources"), manifest.get("media")
    if not isinstance(sources, list) or not sources or not isinstance(media, dict):
        raise ValueError("清单缺少题源或媒体信息")
    for src in sources:
        if not isinstance(src, dict) or not all(is_text(src.get(k)) for k in ("id", "file", "sha256")):
            raise ValueError("清单题源记录无效")
    if any(not isinstance(v, dict) or not is_text(v.get("sha256")) for v in media.values()):
        raise ValueError("清单原片指纹缺失")
    if digest(queue) != manifest["queue_sha256"]:
        raise ValueError("清单内容已变，请从题源重新 scan")
    rows = list(json_lines(queue))
    source_ids = {s["id"] for s in sources}
    if (not rows or len({r["key"] for r in rows}) != len(rows) or
            any(r["source"] not in source_ids for r in rows) or
            manifest.get("coverage") != coverage(rows)):
        raise ValueError("实例清单与题源信息不一致")
    return manifest, rows


def is_text(value):
    return isinstance(value, str) and bool(value.strip())


def seconds(value):
    return (isinstance(value, (int, float)) and not isinstance(value, bool)
            and math.isfinite(value) and value >= 0)


def validate_decision(row, entry):
    status = entry.get("status")
    if status not in (*STATUSES, "missing") or not is_text(entry.get("finding")):
        raise ValueError("需填写支持的 status 和具体 finding")
    if row["structure_issues"] and status == "correct":
        raise ValueError("参考字段冲突尚未解决，不能判正确")
    evidence = entry.get("evidence")
    if not isinstance(evidence, list) or (status != "unverified" and not evidence):
        raise ValueError("需填写 evidence 数组，判定结论须有可复查的依据")
    for ev in evidence:
        if isinstance(ev, dict) and ev.get("kind") == "audio":
            raise ValueError("逐题核验只使用静音可得的依据。若必答点依赖原声，请引用题干并按 invalid_question 退修。")
        if not isinstance(ev, dict) or ev.get("kind") not in KINDS:
            raise ValueError("无效的 evidence.kind")
        if not all(is_text(ev.get(k)) for k in ("locator", "observation")):
            raise ValueError("每条依据均需填写 locator 和 observation")
        cutoff = row["context"].get("query_time_sec")
        timed_citation = cutoff is not None and ("start_sec" in ev or "end_sec" in ev)
        if ev["kind"] in MEDIA_EVIDENCE or timed_citation:
            start, end = ev.get("start_sec"), ev.get("end_sec")
            if not seconds(start) or not seconds(end) or end < start:
                raise ValueError("原片证据需要有效的 start_sec/end_sec")
            if ev["kind"] == "frame" and not row.get("video"):
                raise ValueError("清单未定位到原片，核对视频文件后重新 scan 或说明无法核验")
            measured = row["context"].get("measured_duration_sec")
            duration = row["context"].get("duration_sec")
            if ((seconds(cutoff) and end > cutoff) or
                    (seconds(measured) and end > measured) or
                    (measured is None and seconds(duration) and end > duration + 1e-6)):
                raise ValueError("媒体证据超过该实例的可见截止时间或标注片长")
    if status == "correct" and all(ev["kind"] == "annotation" for ev in evidence):
        raise ValueError("请用原始材料或独立复算证明答案正确")
    if status == "missing" and not any(ev["kind"] == "annotation" for ev in evidence):
        raise ValueError("将已填字段判为缺失时，请引用原字段和其中的填写提示")
    if not row["has_reference"] and status != "missing" and not any(ev["kind"] == "annotation" for ev in evidence):
        raise ValueError("将占位写法恢复为有效答案时，请引用原字段并说明题面为何可用该答案回答")
    return {"status": status, "finding": entry["finding"], "evidence": evidence}


def read_decisions(work, rows, validator=validate_decision):
    keyed = {r["key"]: r for r in rows}
    done = {}
    for entry in json_lines(work / "decisions.jsonl"):
        key = entry.get("key")
        if not is_text(key) or key not in keyed or key in done:
            raise ValueError(f"遇到未知或重复的复核 key {key!r}")
        row = keyed[key]
        if not row["has_reference"] and not any(is_text(v) for v in row["reference_fields"].values()):
            raise ValueError(f"{key} 缺参考答案，系统会直接列为 missing")
        try:
            done[key] = validator(row, entry)
        except ValueError as exc:
            raise ValueError(f"{key}：{exc}") from exc
    return done


def complete_report(manifest, rows, done):
    pending = [r for r in rows if r["has_reference"] and r["key"] not in done]
    if pending:
        raise ValueError(f"仍有 {len(pending)} 个实例未核验，首项为 {pending[0]['key']}；请先完成 decisions.jsonl")
    expected_files = {v: meta["sha256"] for v, meta in manifest["media"].items()}
    for src in manifest["sources"]:
        expected_files[src["file"]] = src["sha256"]
        if src["gold_file"]:
            expected_files[src["gold_file"]] = src["gold_sha256"]
    for filename, expected in expected_files.items():
        if digest(Path(filename)) != expected:
            raise ValueError(f"题源或原片已变动，请对新版本单独复核：{filename}")
    results = []
    for row in rows:
        result = {k: row[k] for k in ("key", "source", "path", "question_id", "prompt", "reference",
                                      "has_reference", "video", "video_resolution", "structure_issues")}
        for k in ("reference_fields", "reference_state", "options", "paired_disagreements"):
            if k in row:
                result[k] = row[k]
        result["context"] = row["context"]
        result.update(done.get(row["key"], {"status": "missing", "finding": "该可作答实例缺参考答案",
                                             "evidence": []}))
        result["has_reference"] = result["status"] != "missing"
        if result["has_reference"] and not row["has_reference"]:
            result["reference"] = row["reference_fields"]
        if row["has_reference"] != result["has_reference"]:
            result["reference_state"] = "reviewed_provided" if result["has_reference"] else "reviewed_missing"
        results.append(result)
    counts = Counter(r["status"] for r in results)
    summary = {**coverage(results), "by_status": {s: counts[s] for s in (*STATUSES, "missing")},
               "all_have_references": not counts["missing"], "all_verified_correct": counts["correct"] == len(rows)}
    sources = [{**src, **coverage([r for r in results if r["source"] == src["id"]])} for src in manifest["sources"]]
    return {"summary": summary, "sources": sources, "media": manifest["media"], "items": results}


def check_queue(args):
    manifest, rows = inventory(args.work)
    if "submission" in manifest:
        gate = manifest["submission"]
        if not isinstance(gate, dict) or gate.get("status") != "passed" or gate.get("ruleVersion") != RULE_VERSION:
            raise ValueError("请先用本版 prepare 校验本轮输入。")
        if checked_review(args.work, language_input(manifest))["status"] != "passed":
            raise ValueError("本轮英文字幕检查已退修，请发布语言结论。")
    if args.command == "item":
        matches = [r for r in rows if r["key"] == args.key]
        if not matches:
            raise ValueError(f"清单中没有该 key {args.key}")
        row = matches[0]
        if args.reference:
            print(encoded(row, 2))
        else:
            fields = ["key", "question_id", "prompt", "context", "options", "video", "video_resolution"]
            print(encoded({k: row[k] for k in fields if k in row}, 2))
        return 0
    done = read_decisions(args.work, rows)
    if args.command == "pending":
        for row in rows:
            if row["key"] not in done and row["has_reference"] != args.missing:
                print(encoded({"key": row["key"], "question_id": row["question_id"]}))
        return 0
    report = complete_report(manifest, rows, done)
    summary = report["summary"]
    put_json(args.work / "report.json", report)
    print(encoded({"report": str(args.work / "report.json"), **summary}))
    return 1 if args.strict and not summary["all_verified_correct"] else 0


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    extract = commands.add_parser("unpack", help="解压题源材料到新目录")
    extract.add_argument("archive", type=Path)
    extract.add_argument("--out", required=True, type=Path)
    extract.add_argument("--max-bytes", type=int, help="可解压产物的总字节预算")
    extract.add_argument("--annotations-only", action="store_true", help="仅取标注，使用另行挂载的原片")
    scan_p = commands.add_parser("scan", help="清点题目与参考答案，创建新工作目录")
    scan_p.add_argument("inputs", type=Path, nargs="+")
    scan_p.add_argument("--work", required=True, type=Path)
    scan_p.add_argument("--gold", type=Path, help="单一题源配套的私有参考")
    scan_p.add_argument("--video", type=lambda x: Path(x).resolve(), help="单一题源对应的原片")
    for name in ("pending", "item", "report"):
        p = commands.add_parser(name)
        p.add_argument("--work", required=True, type=Path)
        if name == "item":
            p.add_argument("--key", required=True)
            p.add_argument("--reference", action="store_true", help="查看原答案和供应商的证据提示")
        elif name == "report":
            p.add_argument("--strict", action="store_true", help="存在未证实正确的实例时返回 1")
        else:
            p.add_argument("--missing", action="store_true", help="列出初步判定缺参考的实例，供核查特殊占位写法")
    args = parser.parse_args()
    try:
        if args.command == "unpack":
            print(encoded({"out": str(args.out), "files": unpack(args.archive, args.out,
                                                                  args.max_bytes, args.annotations_only)}))
        elif args.command == "scan":
            scan(args)
        else:
            return check_queue(args)
    except (ValueError, OSError, zipfile.BadZipFile, RuntimeError, KeyError) as exc:
        print(f"核验中止：{exc}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
