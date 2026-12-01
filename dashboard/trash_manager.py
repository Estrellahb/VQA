#!/usr/bin/env python3
"""Safe soft-delete (move to .trash/ with manifest) for VQA dashboard test packages and files.

Never permanently deletes user files (no rm -rf / unlink). Moves real files and directories
atomically into `<project_root>/.trash/<timestamp>_<kind>_<safe_name>_<rand>/items/...`
along with a `manifest.json` recording original paths, metadata, and DB task snapshots.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import re
import secrets
import shutil
from typing import Any

try:
    from dashboard.remote_api import (
        ApiError,
        RemoteApiService,
        atomic_write_json,
        list_active_workflow_processes,
    )
except ImportError:
    from remote_api import (  # type: ignore[no-redef]
        ApiError,
        RemoteApiService,
        atomic_write_json,
        list_active_workflow_processes,
    )


CN_TZ = timezone(timedelta(hours=8))
SAFE_SLUG_RE = re.compile(r"[^A-Za-z0-9._\-\u4e00-\u9fff]+")


def _now_iso() -> str:
    return datetime.now(CN_TZ).isoformat(timespec="seconds")


def _safe_slug(raw: str, max_len: int = 64) -> str:
    cleaned = SAFE_SLUG_RE.sub("_", str(raw or "").strip()).strip("._-")
    if not cleaned:
        cleaned = "item"
    return cleaned[:max_len]


def _is_pid_alive(pid: Any) -> bool:
    try:
        p = int(pid)
        if p <= 0:
            return False
        os.kill(p, 0)
        return True
    except (TypeError, ValueError, ProcessLookupError, PermissionError):
        return False


def _ensure_under(path: Path, root: Path) -> Path:
    resolved = path.resolve()
    root_resolved = root.resolve()
    if resolved == root_resolved or not str(resolved).startswith(str(root_resolved) + os.sep):
        raise ApiError(f"安全拦截：路径越界 ({path})", status=400)
    return resolved


def _path_size_bytes(path: Path) -> int:
    try:
        if path.is_file():
            return path.stat().st_size
        if path.is_dir():
            total = 0
            for p in path.rglob("*"):
                if p.is_file():
                    try:
                        total += p.stat().st_size
                    except OSError:
                        pass
            return total
    except OSError:
        pass
    return 0


def _move_into_trash(
    src: Path,
    *,
    category: str,
    trash_items_dir: Path,
    project_root: Path,
    trash_root: Path,
) -> dict[str, Any] | None:
    if not src.exists():
        return None
    resolved_src = _ensure_under(src, project_root)
    if str(resolved_src).startswith(str(trash_root.resolve()) + os.sep):
        return None

    is_dir = resolved_src.is_dir()
    size_bytes = _path_size_bytes(resolved_src)
    cat_dir = trash_items_dir / category
    cat_dir.mkdir(parents=True, exist_ok=True)
    dest = cat_dir / resolved_src.name
    if dest.exists():
        stem = resolved_src.stem if not is_dir else resolved_src.name
        suf = resolved_src.suffix if not is_dir else ""
        for idx in range(2, 1000):
            cand = cat_dir / f"{stem}_{idx}{suf}"
            if not cand.exists():
                dest = cand
                break

    shutil.move(str(resolved_src), str(dest))
    return {
        "category": category,
        "original_path": str(resolved_src),
        "trash_path": str(dest),
        "is_dir": is_dir,
        "size_bytes": size_bytes,
    }


def trash_video_package(
    *,
    video_id: str,
    title: str,
    project_root: Path,
    workflow_dir: Path,
    trash_root: Path,
    items_to_move: list[tuple[str, Path]],
    job_ids: set[str],
    inbox_filenames: set[str],
    remote_api: RemoteApiService | None = None,
    recheck_state: dict[str, Any] | None = None,
    clear_recheck_fn: Any = None,
    reason: str = "",
) -> dict[str, Any]:
    """Soft-delete a dashboard test package by moving all local artifacts into `.trash/`."""
    vid = str(video_id or "").strip()
    if not vid or "/" in vid or "\\" in vid or ".." in vid:
        raise ApiError("无效的视频编号", status=400)

    # 1) Safety guard: block deletion if any workflow.py process or pi recheck is actively running
    active_procs = list_active_workflow_processes(workflow_dir)
    for proc in active_procs:
        cmd = str(proc.get("cmd") or "")
        hit = (
            any(jid and jid in cmd for jid in job_ids)
            or any(fn and fn in cmd for fn in inbox_filenames)
        )
        if hit:
            raise ApiError(
                f"该测试包（#{vid}）当前正在运行 workflow.py（PID {proc.get('pid')}），为防止破坏运行中进程文件，请先等待结束或停止对应任务后再移入回收站。",
                status=409,
            )

    if isinstance(recheck_state, dict) and str(recheck_state.get("status") or "") == "running":
        raise ApiError(
            f"该测试包（#{vid}）当前正在执行 pi 复检，请等待复检完成后再移入回收站。",
            status=409,
        )

    # 2) Check DB tasks & atomically mark non-running tasks as 'deleted' BEFORE moving files
    matching_tasks: list[dict[str, Any]] = []
    if remote_api is not None:
        matching_tasks = remote_api.store.find_matching_tasks(
            video_id=vid,
            workflow_job_ids=job_ids,
            filenames=inbox_filenames,
        )
        for t in matching_tasks:
            if t.get("status") == "running" and _is_pid_alive(t.get("pid")):
                raise ApiError(
                    f"该测试包（#{vid}）关联任务 {t.get('task_id')} 正在运行中（PID {t.get('pid')}），请先停止任务后再移入回收站。",
                    status=409,
                )

    # Deduplicate existing file/directory targets
    seen_paths: set[str] = set()
    valid_targets: list[tuple[str, Path]] = []
    for cat, p in items_to_move:
        if not p.exists():
            continue
        rp = _ensure_under(p, project_root)
        key = str(rp)
        if key in seen_paths:
            continue
        seen_paths.add(key)
        valid_targets.append((cat, rp))

    if not valid_targets and not matching_tasks and not recheck_state:
        raise ApiError(f"未找到视频 #{vid} 对应的本地测试包或任务记录", status=404)

    # Mark queued/completed/failed/interrupted tasks deleted FIRST so vqa-worker cannot pick them up mid-move
    marked_tasks: list[dict[str, Any]] = []
    if remote_api is not None and matching_tasks:
        marked_tasks = remote_api.store.mark_tasks_deleted(
            [int(t["id"]) for t in matching_tasks],
            reason=reason or f"前端软删除移入回收站（#{vid}）",
        )

    # 3) Create trash entry and move all files/directories
    stamp = datetime.now(CN_TZ).strftime("%Y%m%d_%H%M%S")
    rand4 = secrets.token_hex(2)
    trash_entry = trash_root / f"{stamp}_video_{_safe_slug(vid)}_{rand4}"
    trash_items_dir = trash_entry / "items"
    trash_items_dir.mkdir(parents=True, exist_ok=True)

    moved: list[dict[str, Any]] = []
    for cat, src in valid_targets:
        rec = _move_into_trash(
            src,
            category=cat,
            trash_items_dir=trash_items_dir,
            project_root=project_root,
            trash_root=trash_root,
        )
        if rec is not None:
            moved.append(rec)

    if clear_recheck_fn is not None and recheck_state is not None:
        try:
            clear_recheck_fn(vid)
        except Exception:
            pass

    manifest = {
        "version": 1,
        "deleted_at": _now_iso(),
        "kind": "video_package",
        "video_id": vid,
        "title": title,
        "reason": reason,
        "moved_count": len(moved),
        "total_bytes": sum(int(m["size_bytes"]) for m in moved),
        "moved_items": moved,
        "db_tasks_marked_deleted": marked_tasks,
        "recheck_state_snapshot": recheck_state,
    }
    manifest_path = trash_entry / "manifest.json"
    atomic_write_json(manifest_path, manifest)

    return {
        "ok": True,
        "video_id": vid,
        "title": title,
        "moved_count": len(moved),
        "tasks_hidden": len(marked_tasks),
        "trash_dir": str(trash_entry),
        "manifest_path": str(manifest_path),
        "moved_items": moved,
    }


def trash_general_file(
    *,
    filename: str,
    general_uploads_dir: Path,
    project_root: Path,
    trash_root: Path,
    reason: str = "",
) -> dict[str, Any]:
    """Soft-delete one file from `general_uploads/` by moving it into `.trash/` with manifest."""
    if not filename or "/" in filename or "\\" in filename or ".." in filename or filename.startswith("."):
        raise ApiError("文件名非法", status=400)
    src = (general_uploads_dir / filename).resolve()
    gen_root = general_uploads_dir.resolve()
    if not str(src).startswith(str(gen_root) + os.sep) or not src.is_file():
        raise ApiError("文件不存在", status=404)

    stamp = datetime.now(CN_TZ).strftime("%Y%m%d_%H%M%S")
    rand4 = secrets.token_hex(2)
    trash_entry = trash_root / f"{stamp}_general_{_safe_slug(Path(filename).stem)}_{rand4}"
    trash_items_dir = trash_entry / "items"
    trash_items_dir.mkdir(parents=True, exist_ok=True)

    rec = _move_into_trash(
        src,
        category="general_upload",
        trash_items_dir=trash_items_dir,
        project_root=project_root,
        trash_root=trash_root,
    )
    if rec is None:
        raise ApiError("移动文件到回收站失败", status=500)

    manifest = {
        "version": 1,
        "deleted_at": _now_iso(),
        "kind": "general_file",
        "filename": filename,
        "reason": reason,
        "moved_count": 1,
        "total_bytes": int(rec["size_bytes"]),
        "moved_items": [rec],
    }
    manifest_path = trash_entry / "manifest.json"
    atomic_write_json(manifest_path, manifest)
    return {
        "ok": True,
        "filename": filename,
        "trash_dir": str(trash_entry),
        "manifest_path": str(manifest_path),
        "moved_item": rec,
    }
