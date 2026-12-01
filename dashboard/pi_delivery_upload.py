#!/usr/bin/env python3
"""Strict chunked upload & validation store for completed pi-audited delivery ZIPs.

Validates that every uploaded delivery ZIP strictly contains:
  1. *_VideoQA.zip (valid inner ZIP with non-empty video.mp4 + valid questions.json)
  2. rollout/<archive_key>/questions.json (valid JSON matching inner questions.json)
  3. rollout/<archive_key>/scores.xlsx (valid Excel workbook with detail rows)
  4. Paired trajectory JSONs: rollout/<archive_key>/<model>/<round>/<qid>.(request|response).json

Valid packages are atomically saved into deliveries/ and registered in delivery_receipts/
so the dashboard displays stages 1-4 as completed and stage 5 as ready for cloud upload.
Invalid packages are rejected immediately with detailed Chinese error reasons.
"""
from __future__ import annotations

from datetime import datetime
import hashlib
import io
import json
import os
from pathlib import Path, PurePosixPath
import re
import secrets
import shutil
import tempfile
import threading
import time
from typing import Any, BinaryIO, Callable
import zipfile

import openpyxl

try:
    from dashboard.delivery_review import (
        _SUMMARY_CACHE,
        _SUMMARY_CACHE_LOCK,
        _parse_detail_headers,
        load_delivery_review,
    )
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
        sanitize_zip_name,
    )
except ImportError:
    from delivery_review import (  # type: ignore[no-redef]
        _SUMMARY_CACHE,
        _SUMMARY_CACHE_LOCK,
        _parse_detail_headers,
        load_delivery_review,
    )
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
        sanitize_zip_name,
    )


INNER_VIDEOQA_RE = re.compile(r"_VideoQA(?:_[^/]*)?\.zip$", re.I)
ROLLOUT_QJSON_RE = re.compile(r"^rollout/([^/]+)/questions\.json$")


def _safe_receipt_stem(video_id: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9._-]", "_", str(video_id or "").strip())
    return cleaned or "unknown"


def _is_unsafe_zip_member(name: str) -> bool:
    if not name or name.startswith("/") or name.startswith("\\") or "\x00" in name:
        return True
    parts = PurePosixPath(name.replace("\\", "/")).parts
    return any(p in ("..", "") for p in parts)


def _sha256_zip_member(zf: zipfile.ZipFile, member: str) -> str:
    h = hashlib.sha256()
    with zf.open(member, "r") as fh:
        while True:
            buf = fh.read(1024 * 1024)
            if not buf:
                break
            h.update(buf)
    return h.hexdigest()


def validate_pi_delivery_zip(zip_path: Path) -> dict[str, Any]:
    """Strictly validate a completed pi delivery ZIP.

    Raises ApiError(400) listing every missing or malformed requirement if invalid.
    Returns extracted metadata dict if valid.
    """
    errors: list[str] = []
    if not zip_path.is_file() or zip_path.stat().st_size <= 0:
        raise ApiError("交付包文件为空或不存在，已打回", status=400, extra={"validation_errors": ["文件为空"]})

    try:
        zf = zipfile.ZipFile(zip_path, "r")
    except (zipfile.BadZipFile, OSError) as exc:
        raise ApiError(
            f"不是有效的 ZIP 压缩包，已打回：{exc}",
            status=400,
            extra={"validation_errors": [f"无效 ZIP：{exc}"]},
        ) from exc

    with zf:
        raw_names = zf.namelist()
        if not raw_names:
            raise ApiError("ZIP 为空压缩包，已打回", status=400, extra={"validation_errors": ["ZIP 为空"]})
        if len(raw_names) != len(set(raw_names)):
            errors.append("ZIP 中存在重复文件路径")

        files = [
            n
            for n in raw_names
            if not n.endswith("/")
            and not n.startswith("__MACOSX/")
            and not Path(n).name.startswith("._")
        ]
        for n in files:
            if _is_unsafe_zip_member(n):
                errors.append(f"存在不安全的压缩包路径：{n}")
                break

        # 1. Check *_VideoQA.zip
        inner_zips = [n for n in files if INNER_VIDEOQA_RE.search(n)]
        inner_member: str | None = None
        inner_qdoc: dict[str, Any] | None = None
        inner_sha256 = ""
        if len(inner_zips) == 0:
            errors.append("缺少内层题包 *_VideoQA.zip")
        elif len(inner_zips) > 1:
            errors.append(f"匹配到多个 *_VideoQA.zip（{len(inner_zips)} 个），仅允许 1 个")
        else:
            inner_member = inner_zips[0]
            try:
                inner_sha256 = _sha256_zip_member(zf, inner_member)
                info = zf.getinfo(inner_member)
                # Extract inner zip to temp file if compressed so ZipFile seeking is fast and reliable
                if info.compress_type == zipfile.ZIP_STORED:
                    inner_fh_ctx = zf.open(inner_member, "r")
                    tmp_inner_path: Path | None = None
                else:
                    fd, tmp_name = tempfile.mkstemp(prefix="pi_inner_", suffix=".zip")
                    os.close(fd)
                    tmp_inner_path = Path(tmp_name)
                    with zf.open(inner_member, "r") as src, tmp_inner_path.open("wb") as dst:
                        shutil.copyfileobj(src, dst, length=1024 * 1024)
                    inner_fh_ctx = tmp_inner_path.open("rb")
                try:
                    with inner_fh_ctx as inner_fh:
                        with zipfile.ZipFile(inner_fh, "r") as izf:
                            inames = [
                                m for m in izf.namelist()
                                if not m.endswith("/") and not m.startswith("__MACOSX/")
                            ]
                            video_members = [m for m in inames if Path(m).name == "video.mp4"]
                            iq_members = [m for m in inames if Path(m).name == "questions.json"]
                            if not video_members:
                                errors.append(f"内层 {inner_member} 缺少 video.mp4")
                            else:
                                v_info = izf.getinfo(video_members[0])
                                if v_info.file_size <= 0:
                                    errors.append(f"内层 {inner_member} 中的 video.mp4 为空文件")
                            if not iq_members:
                                errors.append(f"内层 {inner_member} 缺少 questions.json")
                            else:
                                try:
                                    parsed_iq = json.loads(izf.read(iq_members[0]).decode("utf-8-sig"))
                                    if not isinstance(parsed_iq, dict):
                                        errors.append(f"内层 {inner_member} 的 questions.json 不是 JSON 对象")
                                    else:
                                        inner_qdoc = parsed_iq
                                except Exception as exc:
                                    errors.append(f"内层 {inner_member} 的 questions.json 解析失败：{exc}")
                finally:
                    if tmp_inner_path is not None:
                        tmp_inner_path.unlink(missing_ok=True)
            except (zipfile.BadZipFile, OSError) as exc:
                errors.append(f"内层题包 {inner_member} 无法作为有效 ZIP 打开：{exc}")

        # 2. Check rollout/<archive_key>/questions.json
        rollout_qcards = [n for n in files if ROLLOUT_QJSON_RE.fullmatch(n)]
        archive_key = ""
        rollout_qdoc: dict[str, Any] | None = None
        if len(rollout_qcards) == 0:
            errors.append("缺少 rollout/<archive_key>/questions.json")
        elif len(rollout_qcards) > 1:
            errors.append(f"匹配到多个 rollout/*/questions.json（{len(rollout_qcards)} 个），仅允许 1 个")
        else:
            m = ROLLOUT_QJSON_RE.fullmatch(rollout_qcards[0])
            assert m is not None
            archive_key = m.group(1)
            try:
                parsed_rq = json.loads(zf.read(rollout_qcards[0]).decode("utf-8-sig"))
                if not isinstance(parsed_rq, dict):
                    errors.append("rollout/*/questions.json 不是合法 JSON 对象")
                else:
                    rollout_qdoc = parsed_rq
                    vid = str(parsed_rq.get("video_id") or "").strip()
                    if not vid:
                        errors.append("rollout/*/questions.json 缺少非空的 video_id 字段")
                    qs = parsed_rq.get("questions") or []
                    dlgs = parsed_rq.get("dialogues") or []
                    if not qs and not dlgs:
                        errors.append("rollout/*/questions.json 中 questions 与 dialogues 均为空")
            except Exception as exc:
                errors.append(f"rollout/*/questions.json 解析失败：{exc}")

        if inner_qdoc is not None and rollout_qdoc is not None:
            if inner_qdoc != rollout_qdoc:
                errors.append("内层 *_VideoQA.zip 的 questions.json 与 rollout/*/questions.json 内容不一致")

        # 3. Check rollout/<archive_key>/scores.xlsx
        xlsx_member = f"rollout/{archive_key}/scores.xlsx" if archive_key else ""
        if not archive_key:
            any_xlsx = [n for n in files if re.fullmatch(r"rollout/[^/]+/scores\.xlsx", n)]
            if not any_xlsx:
                errors.append("缺少 rollout/<archive_key>/scores.xlsx")
        elif xlsx_member not in files:
            errors.append(f"缺少评分表 {xlsx_member}")
        else:
            try:
                wb = openpyxl.load_workbook(io.BytesIO(zf.read(xlsx_member)), data_only=False)
                detail_sheet_name = "逐题结果" if "逐题结果" in wb.sheetnames else wb.sheetnames[-1]
                ws = wb[detail_sheet_name]
                header_row, cols = _parse_detail_headers(ws)
                row_count = 0
                for r in range(header_row + 1, ws.max_row + 1):
                    if any(ws.cell(r, cols[k]).value for k in ("model", "round", "question_id")):
                        row_count += 1
                if row_count <= 0:
                    errors.append(f"{xlsx_member} 中没有有效的逐题评分记录")
            except Exception as exc:
                errors.append(f"评分表 {xlsx_member} 损坏或无法读取：{exc}")

        # 4. Check paired trajectory JSONs under rollout/<archive_key>/<model>/<round>/<qid>.(request|response).json
        paired_calls = 0
        models_found: set[str] = set()
        if archive_key:
            traj_pat = re.compile(
                rf"^rollout/{re.escape(archive_key)}/([^/]+)/([^/]+)/([^/]+)\.(request|response)\.json$"
            )
            traj_pairs: dict[tuple[str, str, str], dict[str, str]] = {}
            for n in files:
                tm = traj_pat.fullmatch(n)
                if not tm:
                    continue
                model, rnd, qid, side = tm.groups()
                models_found.add(model)
                traj_pairs.setdefault((model, rnd, qid), {})[side] = n

            if not traj_pairs:
                errors.append(
                    f"缺少轨迹 JSON（需在 rollout/{archive_key}/<model>/<round>/ 下成对包含 .request.json 与 .response.json）"
                )
            else:
                unpaired: list[str] = []
                bad_json: list[str] = []
                for (model, rnd, qid), sides in sorted(traj_pairs.items()):
                    if "request" not in sides or "response" not in sides:
                        missing_side = "request.json" if "request" not in sides else "response.json"
                        unpaired.append(f"{model}/{rnd}/{qid} 缺 {missing_side}")
                    else:
                        paired_calls += 1
                    for member_name in sides.values():
                        try:
                            obj = json.loads(zf.read(member_name).decode("utf-8-sig"))
                            if not isinstance(obj, dict):
                                bad_json.append(f"{member_name} 不是 JSON 对象")
                        except Exception:
                            bad_json.append(f"{member_name} JSON 解析失败")
                if unpaired:
                    sample = "；".join(unpaired[:5])
                    more = f" 等共 {len(unpaired)} 处" if len(unpaired) > 5 else ""
                    errors.append(f"存在不成对的轨迹文件：{sample}{more}")
                if bad_json:
                    sample = "；".join(bad_json[:5])
                    more = f" 等共 {len(bad_json)} 个" if len(bad_json) > 5 else ""
                    errors.append(f"轨迹 JSON 损坏：{sample}{more}")
        else:
            any_traj = [
                n for n in files
                if re.fullmatch(r"rollout/[^/]+/[^/]+/[^/]+/[^/]+\.(request|response)\.json", n)
            ]
            if not any_traj:
                errors.append("缺少轨迹 JSON（rollout/<archive_key>/<model>/<round>/<qid>.request/response.json）")

    if errors:
        raise ApiError(
            "交付包结构不符合要求，已打回：\n" + "\n".join(f"• {e}" for e in errors),
            status=400,
            extra={"validation_errors": errors},
        )

    assert rollout_qdoc is not None
    return {
        "video_id": str(rollout_qdoc.get("video_id") or "").strip(),
        "video_title": str(rollout_qdoc.get("video_title") or "").strip(),
        "video_category": str(rollout_qdoc.get("video_category") or "").strip(),
        "video_subcategory": str(rollout_qdoc.get("video_subcategory") or "").strip(),
        "duration_sec": rollout_qdoc.get("duration_sec"),
        "archive_key": archive_key,
        "inner_member": inner_member or "",
        "inner_sha256": inner_sha256,
        "xlsx_member": xlsx_member,
        "paired_calls": paired_calls,
        "models": sorted(models_found),
    }


class PiDeliveryUploadStore:
    """Chunked upload store for completed pi-audited delivery ZIPs."""

    def __init__(
        self,
        deliveries_dir: Path,
        receipts_dir: Path,
        *,
        on_registered: Callable[[str], None] | None = None,
    ) -> None:
        self.deliveries_dir = deliveries_dir.resolve()
        self.receipts_dir = receipts_dir.resolve()
        self.tmp_dir = self.deliveries_dir / ".pi_upload_tmp"
        self._on_registered = on_registered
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

    def init_upload(self, payload: dict[str, Any]) -> dict[str, Any]:
        safe_name = sanitize_zip_name(str(payload.get("filename") or ""))
        try:
            total_size = int(payload.get("size") if payload.get("size") is not None else -1)
        except (TypeError, ValueError) as exc:
            raise ApiError("文件大小必须是整数", status=400) from exc
        if total_size <= 0 or total_size > MAX_UPLOAD_BYTES:
            raise ApiError("文件大小无效（需在 1 B ~ 10 GiB 之间）", status=400)

        parallel = bool(parse_optional_bool(payload.get("parallel"), default=False))
        self.tmp_dir.mkdir(parents=True, exist_ok=True)
        upload_id = secrets.token_hex(12)
        part_path = self._part_path(upload_id)
        if parallel:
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

            new_size = part.stat().st_size
            sess["received"] = new_size
            atomic_write_json(self._meta_path(upload_id), sess)
            return {
                "ok": True,
                "upload_id": upload_id,
                "written": written,
                "received": new_size,
                "next_offset": new_size,
                "size": sess["size"],
            }

    def cancel_upload(self, upload_id: str) -> dict[str, Any]:
        with self._lock:
            self._sessions.pop(upload_id, None)
            self._chunk_locks.pop(upload_id, None)
        self._part_path(upload_id).unlink(missing_ok=True)
        self._meta_path(upload_id).unlink(missing_ok=True)
        return {"ok": True, "upload_id": upload_id, "cancelled": True}

    def complete_upload(self, upload_id: str) -> dict[str, Any]:
        sess, lock = self._get_session(upload_id)
        part = self._part_path(upload_id)
        meta_path = self._meta_path(upload_id)

        with lock:
            if not part.is_file():
                raise ApiError("上传临时文件已丢失，请重新上传", status=404)
            actual_size = part.stat().st_size
            if actual_size != sess["size"]:
                raise ApiError(
                    f"文件上传不完整（已接收 {actual_size} B，预期 {sess['size']} B）",
                    status=400,
                )
            if sess.get("parallel") and not is_complete_ranges(sess.get("ranges") or [], sess["size"]):
                got = ranges_total_bytes(sess.get("ranges") or [])
                raise ApiError(
                    f"并行分片未完整覆盖全部字节（已收 {got} B / 预期 {sess['size']} B）",
                    status=400,
                )

            try:
                info = validate_pi_delivery_zip(part)
            except ApiError:
                part.unlink(missing_ok=True)
                meta_path.unlink(missing_ok=True)
                with self._lock:
                    self._sessions.pop(upload_id, None)
                    self._chunk_locks.pop(upload_id, None)
                raise

            self.deliveries_dir.mkdir(parents=True, exist_ok=True)
            self.receipts_dir.mkdir(parents=True, exist_ok=True)

            dest = self.deliveries_dir / sess["filename"]
            backup_path = ""
            if dest.is_file():
                backup_dir = self.deliveries_dir / ".backups"
                backup_dir.mkdir(parents=True, exist_ok=True)
                stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
                bak = backup_dir / f"{dest.stem}.{stamp}.upload_bak.zip"
                shutil.copy2(dest, bak)
                backup_path = str(bak)
                old_baks = sorted(backup_dir.glob(f"{dest.stem}.*.bak.zip"))
                for obs in old_baks[:-3]:
                    obs.unlink(missing_ok=True)

            os.replace(part, dest)
            meta_path.unlink(missing_ok=True)
            with self._lock:
                self._sessions.pop(upload_id, None)
                self._chunk_locks.pop(upload_id, None)

        # Invalidate summary cache for dest
        resolved = str(dest.resolve())
        with _SUMMARY_CACHE_LOCK:
            for k in [k for k in _SUMMARY_CACHE if k[0] == resolved]:
                _SUMMARY_CACHE.pop(k, None)

        review = load_delivery_review(dest)
        comp = review["compliance"]
        vid = info["video_id"]

        receipt_path = self.receipts_dir / f"{_safe_receipt_stem(vid)}_receipt.json"
        existing_receipt = read_json_safe(receipt_path)
        receipt: dict[str, Any] = dict(existing_receipt) if isinstance(existing_receipt, dict) else {}
        receipt.update({
            "video_id": vid,
            "video_title": info["video_title"],
            "video_category": info["video_category"],
            "video_subcategory": info["video_subcategory"],
            "archive_key": info["archive_key"],
            "output": str(dest),
            "inner_sha256": info["inner_sha256"],
            "paired_calls": info["paired_calls"],
            "required_models": info["models"],
            "platform_test": "通过",
            "case_acceptance": "通过" if comp["compliant"] else "待人工审核",
            "status": "待上传云盘",
            "source": "dashboard_pi_upload",
            "uploaded_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "uploaded_ts": time.time(),
        })
        atomic_write_json(receipt_path, receipt)

        if self._on_registered is not None:
            try:
                self._on_registered(vid)
            except Exception:
                pass

        return {
            "ok": True,
            "video_id": vid,
            "video_title": info["video_title"],
            "video_category": info["video_category"],
            "archive_key": info["archive_key"],
            "saved_name": dest.name,
            "saved_path": str(dest),
            "size": dest.stat().st_size,
            "paired_calls": info["paired_calls"],
            "compliance": comp,
            "receipt_file": receipt_path.name,
            "backup_path": backup_path,
        }
