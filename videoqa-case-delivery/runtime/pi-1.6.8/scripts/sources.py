"""Locate source annotations and media in the supported Video QA delivery layouts."""
from __future__ import annotations

import os
import shutil
import stat
import tempfile
import zipfile
from pathlib import Path, PurePosixPath

MEDIA = {".mp4", ".mkv", ".mov", ".webm", ".m4v", ".avi"}
IGNORED = {"__MACOSX", "评测资料", "records", "scores", "traces", "node_modules", "__pycache__"}
PRIMARY = {"annotations.json", "questions.json", "questions.jsonl", "questions.public.json"}


def source_files(inputs):
    files = []
    for value in inputs:
        path = Path(value).resolve()
        if path.is_file():
            if path.suffix.lower() == ".zip":
                raise ValueError(f"{path} 为 ZIP，请先用 unpack 解压到新目录")
            files.append(path)
            continue
        if not path.is_dir():
            raise ValueError(f"找不到题源 {path}")
        found = []
        for base, dirs, names in os.walk(path):
            dirs[:] = sorted(d for d in dirs if not d.startswith(".") and d not in IGNORED)
            folder = Path(base)
            for name in sorted(names):
                entry = folder / name
                if name.startswith(".") or entry.suffix.lower() not in {".json", ".jsonl"}:
                    continue
                if (name in PRIMARY or folder.name == "annotations"
                        or (folder.name.startswith("demo") and name == folder.name + ".json")):
                    found.append(entry.resolve())
        if not found:
            raise ValueError(f"{path} 中未识别题源目录结构，请明确传入题目 JSON/JSONL 文件")
        files.extend(found)
    if len(files) != len(set(files)):
        raise ValueError("题源路径重复，请只选择一个版本并去除重复输入")
    return files


def case_root(source):
    if source.parent.name in {"annotations", "questions", "reference"}:
        return source.parent.parent
    return source.parent


def paired_gold(source):
    if source.name != "questions.public.json":
        return None
    case = case_root(source)
    candidates = {p.resolve() for folder in {source.parent, case, case / "reference"}
                  for name in ("gold.private.json", "reference.private.json")
                  if (p := folder / name).is_file()}
    if len(candidates) > 1:
        raise ValueError(f"{source} 有多个候选答案文件，请单独指定题源和 --gold")
    return next(iter(candidates), None)


def select_video(source, context, override):
    if override:
        if not override.is_file():
            raise ValueError(f"找不到指定原片 {override}")
        return override, "explicit"
    root = case_root(source)
    folders = {source.parent, root, root / "video", root / "videos"}
    declared = context.get("video_file")
    if isinstance(declared, str) and declared:
        rel = Path(declared)
        if not rel.is_absolute():
            matches = {(folder / rel).resolve() for folder in folders}
            matches = {p for p in matches if p.is_relative_to(root) and p.is_file()}
            if len(matches) == 1:
                return next(iter(matches)), "declared"
        return None, f"标注中的视频 {declared!r} 无法唯一定位，可显式传入 --video"
    candidates = {p.resolve() for folder in folders if folder.is_dir() for p in folder.iterdir()
                  if p.is_file() and p.suffix.lower() in MEDIA and p.resolve().is_relative_to(root)}
    if len(candidates) == 1:
        return next(iter(candidates)), "single_video_in_case"
    by_name = {p for p in candidates if p.stem in {source.stem, context.get("video_id")}}
    if len(by_name) == 1:
        return next(iter(by_name)), "matched_name"
    return None, "未找到唯一的原片，可单独指定题源和 --video"


def unpack(archive, destination, max_bytes=None, annotations_only=False):
    """Copy question data and original media into a fresh directory, preserving paths."""
    archive = Path(archive)
    destination = Path(destination).absolute()
    if destination.exists():
        raise ValueError(f"解包目录已存在 {destination}")
    if max_bytes is not None and max_bytes <= 0:
        raise ValueError("解包可用字节数须为正数")
    destination.parent.mkdir(parents=True, exist_ok=True)
    extensions = {".json", ".jsonl", ".vtt", ".srt", ".txt", ".md"}
    if not annotations_only:
        extensions |= MEDIA | {".wav"}
    with tempfile.TemporaryDirectory(dir=destination.parent) as temp, zipfile.ZipFile(archive) as z:
        stage = Path(temp) / "source"
        stage.mkdir()
        selected = []
        for member in z.infolist():
            parts = PurePosixPath(member.filename).parts
            if not parts or member.is_dir():
                continue
            if (parts[0] == "/" or ".." in parts or "\\" in member.filename
                    or ":" in parts[0] or stat.S_ISLNK(member.external_attr >> 16)):
                raise ValueError(f"不支持的归档路径 {member.filename!r}")
            if any(p.startswith(".") or p in IGNORED for p in parts):
                continue
            target = stage.joinpath(*parts)
            if target.suffix.lower() not in extensions:
                continue
            selected.append((member, target))
        if not selected:
            raise ValueError("ZIP 中没有可供核验的标注或原始材料")
        required = sum(member.file_size for member, _ in selected)
        free = shutil.disk_usage(destination.parent).free
        budget = min(free, max_bytes) if max_bytes is not None else free
        if required > budget:
            raise ValueError(f"所选归档内容需 {required} 字节，可用 {budget} 字节。"
                             "可使用平台已挂载的原片并仅解出标注。")
        for member, target in selected:
            target.parent.mkdir(parents=True, exist_ok=True)
            with z.open(member) as src, target.open("xb") as dst:
                shutil.copyfileobj(src, dst, length=1 << 20)
        stage.rename(destination)
    return len(selected)
