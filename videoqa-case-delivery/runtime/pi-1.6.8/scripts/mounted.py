"""Bind a read-only platform payload to its file manifest and submission version."""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import re
import stat

from submission import invalid_constant, payload_layout, unique_object


def file_digest(path):
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def read_context(path):
    try:
        return json.loads(path.read_text(encoding="utf-8-sig"),
                          object_pairs_hook=unique_object, parse_constant=invalid_constant)
    except (OSError, ValueError) as exc:
        raise OSError(f"无法读取平台输入清单 {path}：{exc}") from exc


def mounted_inventory(root, manifest_path, task_path, input_version=None):
    root = Path(root).absolute()
    manifest_path, task_path = Path(manifest_path).resolve(), Path(task_path).resolve()
    if root.is_symlink() or not root.is_dir() or root.resolve() != root:
        raise OSError("平台输入目录不存在或包含符号链接，请使用真实的只读挂载路径。")
    if any(path.is_relative_to(root) for path in (manifest_path, task_path)):
        raise OSError("输入清单和任务上下文必须来自平台，不能取自供应商题包内部。")
    context_hashes = (file_digest(manifest_path), file_digest(task_path))
    context, entries = read_context(task_path), read_context(manifest_path)
    if (not isinstance(context, dict) or context.get("workspacePath") != str(root)
            or any(type(context.get(key)) is not int or context[key] <= 0
                   for key in ("projectId", "taskId", "baselineVersionId"))):
        raise OSError("平台任务上下文缺少项目、题目、输入版本或挂载路径绑定。")
    version = str(context["baselineVersionId"])
    if input_version is not None and str(input_version) != version:
        raise OSError("指定的输入版本与平台本轮 baselineVersionId 不一致。")
    if not isinstance(entries, list) or not entries:
        raise OSError("平台文件清单必须包含本轮完整文件列表。")
    indexed = {}
    for entry in entries:
        name = entry.get("path") if isinstance(entry, dict) else None
        if (not isinstance(name, str) or not name or "\\" in name
                or any(part in ("", ".", "..") for part in name.split("/"))
                or ":" in name.split("/")[0] or name in indexed):
            raise OSError("平台文件清单含无效或重复路径。")
        if (type(entry.get("size")) is not int or entry["size"] < 0
                or not isinstance(entry.get("sha256"), str)
                or not re.fullmatch(r"[0-9a-f]{64}", entry["sha256"])
                or entry.get("absolutePath") != str(root / name)):
            raise OSError(f"平台文件清单缺少有效的大小、SHA256 或真实路径：{name}")
        indexed[name] = entry

    files, directories, observed = {}, set(), []
    def onerror(exc):
        raise exc
    for folder, dirs, names in os.walk(root, followlinks=False, onerror=onerror):
        for name in sorted(dirs + names):
            path = Path(folder) / name
            relative = path.relative_to(root).as_posix()
            mode = path.lstat().st_mode
            ignored = relative.split("/")[0] == "__MACOSX" or name == ".DS_Store"
            if stat.S_ISDIR(mode):
                if not ignored:
                    directories.add(relative)
                continue
            if not stat.S_ISREG(mode):
                raise OSError(f"平台挂载包含非普通文件：{relative}")
            record = indexed.get(relative)
            if record is None:
                raise OSError(f"平台挂载出现清单外文件：{relative}")
            before = path.stat()
            actual = file_digest(path)
            after = path.stat()
            identity = lambda value: (value.st_dev, value.st_ino, value.st_size, value.st_mtime_ns)
            if identity(before) != identity(after) or before.st_size != record["size"] or actual != record["sha256"]:
                raise OSError(f"平台挂载文件与本轮清单不一致：{relative}")
            observed.append({"path": relative, "size": before.st_size, "sha256": actual})
            if not ignored:
                files[relative] = path
    if set(indexed) != {entry["path"] for entry in observed}:
        raise OSError("平台清单中的文件未完整挂载，请恢复本轮输入后重试。")
    if context_hashes != (file_digest(manifest_path), file_digest(task_path)):
        raise OSError("平台输入清单在核验期间发生变化，请重新读取本轮输入。")
    binding = {"root": str(root), "manifestPath": str(manifest_path), "taskContextPath": str(task_path),
               "manifestSha256": context_hashes[0], "taskContextSha256": context_hashes[1],
               "projectId": context["projectId"], "taskId": context["taskId"], "inputVersion": version,
               "files": sorted(observed, key=lambda entry: entry["path"])}
    canonical = {key: binding[key] for key in ("projectId", "taskId", "inputVersion", "files")}
    fingerprint = hashlib.sha256(json.dumps(canonical, sort_keys=True, separators=(",", ":"),
                                          ensure_ascii=False).encode("utf-8")).hexdigest()
    return binding, fingerprint, files, directories


def mounted_payload(files, directories):
    payload = payload_layout(files, directories, "平台解包目录")
    return payload["questions.json"].parent
