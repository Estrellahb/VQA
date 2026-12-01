#!/usr/bin/env python3
"""Isolated chunked general file upload store (stdlib only).

Stores arbitrary user files in <VQA_ROOT>/general_uploads/ without
touching VideoQA_Validation_Workflow/inbox/, remote_jobs.db, or any workflow queue.
"""
from __future__ import annotations

from datetime import datetime
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import shutil
import threading
import time
from typing import Any, BinaryIO
from urllib.parse import quote

try:
    from dashboard.remote_api import (
        ApiError,
        MAX_CHUNK_BYTES,
        MAX_UPLOAD_BYTES,
        atomic_write_json,
        is_complete_ranges,
        merge_byte_ranges,
        parse_optional_bool,
        preallocate_part_file,
        pwrite_stream,
        ranges_total_bytes,
        read_json_safe,
        sha256_file,
    )
except ImportError:
    from remote_api import (  # type: ignore[no-redef]
        ApiError,
        MAX_CHUNK_BYTES,
        MAX_UPLOAD_BYTES,
        atomic_write_json,
        is_complete_ranges,
        merge_byte_ranges,
        parse_optional_bool,
        preallocate_part_file,
        pwrite_stream,
        ranges_total_bytes,
        read_json_safe,
        sha256_file,
    )


SAFE_GENERAL_NAME_RE = re.compile(r'[<>:"/\\|?*\x00-\x1f]')


def sanitize_general_filename(raw_name: str) -> str:
    base = Path(str(raw_name or "")).name.strip()
    base = SAFE_GENERAL_NAME_RE.sub("_", base).strip()
    if not base or base in (".", "..") or base.startswith("."):
        raise ApiError("文件名无效（不能以点开头或包含非法路径）", status=400)
    if len(base) > 220:
        suffix = Path(base).suffix[:20]
        stem = base[: 220 - len(suffix)]
        base = f"{stem}{suffix}"
    return base


def _fmt_mtime(ts: float | None) -> str:
    if not ts:
        return ""
    return datetime.fromtimestamp(ts).strftime("%Y-%m-%d %H:%M:%S")


class GeneralFileUploadStore:
    """Chunked upload & listing store for arbitrary files in an isolated directory."""

    def __init__(self, target_dir: Path) -> None:
        self.target_dir = target_dir.resolve()
        self.tmp_dir = self.target_dir / ".upload_tmp"
        self._lock = threading.RLock()
        self._chunk_locks: dict[str, threading.Lock] = {}
        self._sessions: dict[str, dict[str, Any]] = {}
        self._load_persisted()

    def _meta_path(self, upload_id: str) -> Path:
        return self.tmp_dir / f"{upload_id}.meta.json"

    def _part_path(self, upload_id: str) -> Path:
        return self.tmp_dir / f"{upload_id}.part"

    def _load_persisted(self) -> None:
        if not self.tmp_dir.is_dir():
            return
        now_ts = time.time()
        for meta_file in sorted(self.tmp_dir.glob("*.meta.json")):
            data = read_json_safe(meta_file)
            if not isinstance(data, dict) or not data.get("upload_id"):
                continue
            uid = str(data["upload_id"])
            part = self._part_path(uid)
            created_at = float(data.get("created_at") or 0)
            if not part.is_file() or (created_at and now_ts - created_at > 48 * 3600):
                meta_file.unlink(missing_ok=True)
                part.unlink(missing_ok=True)
                continue
            if data.get("parallel"):
                rngs = data.get("ranges") or []
                data["ranges"] = [[int(a), int(b)] for a, b in rngs if isinstance(a, int) and isinstance(b, int)]
                data["received"] = ranges_total_bytes(data["ranges"])
            else:
                data["received"] = part.stat().st_size
            self._sessions[uid] = data
            self._chunk_locks[uid] = threading.Lock()

    def _get_session(self, upload_id: str) -> tuple[dict[str, Any], threading.Lock]:
        if not upload_id or "/" in upload_id or ".." in upload_id:
            raise ApiError("上传会话 ID 无效", status=400)
        with self._lock:
            sess = self._sessions.get(upload_id)
            lock = self._chunk_locks.get(upload_id)
        if not sess or not lock:
            raise ApiError("上传会话不存在或已过期", status=404)
        return sess, lock

    def _resolve_dest(self, safe_name: str, sha256: str, size_bytes: int) -> tuple[Path, bool]:
        self.target_dir.mkdir(parents=True, exist_ok=True)
        cand = self.target_dir / safe_name
        if not cand.exists():
            return cand, False
        if cand.is_file() and cand.stat().st_size == size_bytes and sha256_file(cand) == sha256:
            return cand, True

        p = Path(safe_name)
        stem = p.stem or safe_name
        suffix = p.suffix
        for idx in range(2, 10000):
            alt = self.target_dir / f"{stem}_{idx}{suffix}"
            if not alt.exists():
                return alt, False
            if alt.is_file() and alt.stat().st_size == size_bytes and sha256_file(alt) == sha256:
                return alt, True
        return self.target_dir / f"{stem}_{sha256[:8]}{suffix}", False

    def init_upload(self, payload: dict[str, Any]) -> dict[str, Any]:
        safe_name = sanitize_general_filename(str(payload.get("filename") or ""))
        try:
            total_size = int(payload.get("size") if payload.get("size") is not None else -1)
        except (TypeError, ValueError) as exc:
            raise ApiError("文件大小必须是整数", status=400) from exc
        if total_size < 0 or total_size > MAX_UPLOAD_BYTES:
            raise ApiError("文件大小无效（需在 0 B ~ 10 GiB 之间）", status=400)

        parallel = bool(parse_optional_bool(payload.get("parallel"), default=False))
        self.tmp_dir.mkdir(parents=True, exist_ok=True)
        upload_id = secrets.token_hex(12)
        part_path = self._part_path(upload_id)
        if parallel and total_size > 0:
            preallocate_part_file(part_path, total_size)
        else:
            part_path.write_bytes(b"")
        sess = {
            "upload_id": upload_id,
            "filename": safe_name,
            "size": total_size,
            "received": 0,
            "parallel": parallel,
            "ranges": [],
            "created_at": time.time(),
        }
        atomic_write_json(self._meta_path(upload_id), sess)
        with self._lock:
            self._sessions[upload_id] = sess
            self._chunk_locks[upload_id] = threading.Lock()

        return {
            "ok": True,
            "upload_id": upload_id,
            "filename": safe_name,
            "size": total_size,
            "next_offset": 0,
            "parallel": parallel,
            "chunk_max_bytes": MAX_CHUNK_BYTES,
            "target_dir": str(self.target_dir),
        }

    def get_upload_status(self, upload_id: str) -> dict[str, Any]:
        sess, lock = self._get_session(upload_id)
        with lock:
            part = self._part_path(upload_id)
            if sess.get("parallel"):
                rngs = sess.get("ranges") or []
                actual = ranges_total_bytes(rngs)
                next_off = rngs[0][1] if (rngs and rngs[0][0] == 0) else 0
            else:
                actual = part.stat().st_size if part.is_file() else 0
                next_off = actual
                rngs = [[0, actual]] if actual > 0 else []
            sess["received"] = actual
            return {
                "ok": True,
                "upload_id": upload_id,
                "filename": sess["filename"],
                "size": sess["size"],
                "received": actual,
                "next_offset": next_off,
                "parallel": bool(sess.get("parallel", False)),
                "ranges": rngs,
                "remaining": max(0, sess["size"] - actual),
            }

    def write_chunk(
        self,
        upload_id: str,
        rfile: BinaryIO,
        content_length: int,
        offset: int | None = None,
    ) -> dict[str, Any]:
        sess, lock = self._get_session(upload_id)
        if content_length <= 0 or content_length > MAX_CHUNK_BYTES:
            raise ApiError(f"分片大小异常（需 1 B ~ {MAX_CHUNK_BYTES // (1024 * 1024)} MiB）", status=400)

        part = self._part_path(upload_id)
        if sess.get("parallel"):
            if offset is None:
                raise ApiError("并行上传模式必须提供 offset", status=400)
            if offset < 0 or offset + content_length > sess["size"]:
                raise ApiError(
                    f"分片偏移或范围无效 ({offset}..{offset + content_length} / {sess['size']})",
                    status=400,
                )
            if not part.is_file():
                raise ApiError("上传临时文件已丢失，请重新上传", status=404)
            written = pwrite_stream(part, rfile, offset, content_length)
            if written != content_length:
                raise ApiError(f"分片传输提前中断：期望 {content_length} B，实际收到 {written} B", status=400)
            with lock:
                sess["ranges"] = merge_byte_ranges(sess.get("ranges") or [], offset, offset + written)
                received = ranges_total_bytes(sess["ranges"])
                sess["received"] = received
                atomic_write_json(self._meta_path(upload_id), sess)
                next_off = sess["ranges"][0][1] if (sess["ranges"] and sess["ranges"][0][0] == 0) else 0
            return {
                "ok": True,
                "upload_id": upload_id,
                "offset": offset,
                "written": written,
                "received": received,
                "next_offset": next_off,
                "size": sess["size"],
                "parallel": True,
            }

        with lock:
            if not part.is_file():
                raise ApiError("上传临时文件已丢失，请重新上传", status=404)
            current_size = part.stat().st_size
            write_offset = current_size if offset is None else offset
            if write_offset < 0 or write_offset > current_size:
                raise ApiError(
                    f"分片偏移异常（offset={write_offset}, current={current_size}）",
                    status=409,
                    extra={"next_offset": current_size, "received": current_size},
                )
            if write_offset + content_length > sess["size"]:
                raise ApiError(
                    f"分片超出预期文件大小 ({write_offset + content_length} > {sess['size']})",
                    status=400,
                )

            written = 0
            remaining = content_length
            with part.open("r+b") as fh:
                fh.seek(write_offset)
                while remaining > 0:
                    buf = rfile.read(min(remaining, 1024 * 1024))
                    if not buf:
                        break
                    fh.write(buf)
                    written += len(buf)
                    remaining -= len(buf)
                fh.flush()

            new_size = part.stat().st_size
            sess["received"] = new_size
            atomic_write_json(self._meta_path(upload_id), sess)
            if written != content_length:
                raise ApiError(
                    f"分片传输提前中断：期望 {content_length} B，实际收到 {written} B",
                    status=400,
                    extra={"next_offset": new_size, "received": new_size},
                )
            return {
                "ok": True,
                "upload_id": upload_id,
                "offset": write_offset,
                "written": written,
                "received": new_size,
                "next_offset": new_size,
                "size": sess["size"],
            }

    def cancel_upload(self, upload_id: str) -> dict[str, Any]:
        with self._lock:
            sess = self._sessions.pop(upload_id, None)
            self._chunk_locks.pop(upload_id, None)
        self._part_path(upload_id).unlink(missing_ok=True)
        self._meta_path(upload_id).unlink(missing_ok=True)
        return {"ok": True, "cancelled": sess is not None}

    def complete_upload(self, upload_id: str) -> dict[str, Any]:
        sess, lock = self._get_session(upload_id)
        part = self._part_path(upload_id)
        meta = self._meta_path(upload_id)

        with lock:
            with self._lock:
                self._sessions.pop(upload_id, None)
                self._chunk_locks.pop(upload_id, None)
            try:
                if not part.is_file():
                    raise ApiError("上传临时文件不存在", status=404)
                actual_size = part.stat().st_size
                if actual_size != sess["size"]:
                    raise ApiError(
                        f"字节数不完整：已收 {actual_size} / 预期 {sess['size']}",
                        status=400,
                    )
                if sess.get("parallel") and not is_complete_ranges(sess.get("ranges") or [], sess["size"]):
                    got = ranges_total_bytes(sess.get("ranges") or [])
                    raise ApiError(
                        f"并行分片未完整覆盖全部字节：已收 {got} / 预期 {sess['size']}",
                        status=400,
                    )
                actual_sha = sha256_file(part)
                dest, reused = self._resolve_dest(sess["filename"], actual_sha, actual_size)
                if reused:
                    part.unlink(missing_ok=True)
                else:
                    os.chmod(part, 0o644)
                    shutil.move(str(part), str(dest))
                meta.unlink(missing_ok=True)
                return {
                    "ok": True,
                    "deduplicated": reused,
                    "saved_name": dest.name,
                    "original_filename": sess["filename"],
                    "size": actual_size,
                    "sha256": actual_sha,
                    "path": str(dest),
                    "download_url": f"/api/files/download/{quote(dest.name)}",
                }
            except Exception:
                part.unlink(missing_ok=True)
                meta.unlink(missing_ok=True)
                raise

    def list_files(self) -> dict[str, Any]:
        files: list[dict[str, Any]] = []
        if self.target_dir.is_dir():
            for p in self.target_dir.iterdir():
                if not p.is_file() or p.name.startswith("."):
                    continue
                st = p.stat()
                files.append({
                    "name": p.name,
                    "size": st.st_size,
                    "mtime": _fmt_mtime(st.st_mtime),
                    "mtime_ts": st.st_mtime,
                    "path": str(p),
                    "download_url": f"/api/files/download/{quote(p.name)}",
                })
        files.sort(key=lambda x: x["mtime_ts"], reverse=True)
        for f in files:
            f.pop("mtime_ts", None)
        return {
            "ok": True,
            "target_dir": str(self.target_dir),
            "count": len(files),
            "files": files,
        }

    def resolve_download(self, raw_name: str) -> Path:
        if not raw_name or "/" in raw_name or "\\" in raw_name or ".." in raw_name or raw_name.startswith("."):
            raise ApiError("文件名非法", status=400)
        target = (self.target_dir / raw_name).resolve()
        if not str(target).startswith(str(self.target_dir) + os.sep) or not target.is_file():
            raise ApiError("文件不存在", status=404)
        return target
