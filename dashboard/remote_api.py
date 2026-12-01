#!/usr/bin/env python3
"""Server-to-server chunked ZIP upload, strict VQA intake, bounded Gemini queue,
job status inspection, resume trigger, and result ZIP download (stdlib only).
"""
from __future__ import annotations

from collections import Counter
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import fcntl
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import secrets
import shlex
import shutil
import sqlite3
import stat
import subprocess
import sys
import threading
import time
from typing import Any, BinaryIO
import zipfile


CN_TZ = timezone(timedelta(hours=8))

MAX_UPLOAD_BYTES = 10 * 1024**3          # 10 GiB per ZIP (no 200 MiB cap)
MAX_UNCOMPRESSED_BYTES = 20 * 1024**3    # 20 GiB uncompressed (matches receive.py)
MAX_CHUNK_BYTES = 64 * 1024**2           # 64 MiB per chunk

SAFE_FILENAME_RE = re.compile(r'[<>:"/\\|?*\x00-\x1f]')
SAFE_VIDEO_ID_RE = re.compile(r"^[A-Za-z0-9_-]+$")
SHA256_RE = re.compile(r"^[0-9a-fA-F]{64}$")
BATCH_TAG_RE = re.compile(r"^[A-Za-z0-9._:@/\-]{1,80}$")
CONTENT_RANGE_RE = re.compile(r"^bytes\s+(\d+)-(\d+)/(\d+|\*)$", re.I)
TASK_ID_RE = re.compile(r"^(?:task_)?(\d+)$")
VIDEO_ID_RE = re.compile(r"(?:^|[_\-\s])(\d{2,5})(?:$|[_\-\.])")
MODEL_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$")

KNOWN_EVAL_MODELS: tuple[dict[str, str], ...] = (
    {
        "id": "gemini-4-neon",
        "label": "Gemini 4 Neon",
        "short": "NEON",
        "role": "NEON",
        "default_protocol": "gemini_native",
        "default_video_mode": "gemini_inline",
    },
    {
        "id": "gemini-4-argon",
        "label": "Gemini 4 Argon",
        "short": "ARGON",
        "role": "ARGON",
        "default_protocol": "gemini_native",
        "default_video_mode": "gemini_inline",
    },
    {
        "id": "gemini-4-carbon",
        "label": "Gemini 4 Carbon",
        "short": "CARBON",
        "role": "CARBON",
        "default_protocol": "gemini_native",
        "default_video_mode": "gemini_inline",
    },
    {
        "id": "claude-opus-5-5",
        "label": "Claude Opus 5.5",
        "short": "OPUS 5.5",
        "role": "SOLVER",
        "default_protocol": "anthropic_messages",
        "default_video_mode": "image_frames",
    },
)
KNOWN_EVAL_MODEL_IDS: tuple[str, ...] = tuple(m["id"] for m in KNOWN_EVAL_MODELS)


def normalize_eval_models(raw: Any, *, allow_empty: bool = False) -> list[str] | None:
    if raw is None:
        return None
    items = [raw] if isinstance(raw, str) else list(raw) if isinstance(raw, (list, tuple)) else None
    if items is None:
        raise ApiError("models 必须为模型名称列表或逗号分隔字符串", status=400)
    out: list[str] = []
    for item in items:
        for part in re.split(r"[,\s]+", str(item or "").strip()):
            if not part:
                continue
            if not MODEL_ID_RE.fullmatch(part) or ".." in part:
                raise ApiError(f"无效的模型名称: {part}", status=400)
            if part not in out:
                out.append(part)
    if not out and not allow_empty:
        raise ApiError("至少需要勾选 1 个评测模型", status=400)
    return out


def normalize_eval_rounds(raw: Any) -> int | None:
    if raw is None or raw == "":
        return None
    try:
        val = int(raw)
    except (TypeError, ValueError) as exc:
        raise ApiError("rounds 必须为 1-5 之间的整数", status=400) from exc
    if val < 1 or val > 5:
        raise ApiError("rounds 必须在 1 到 5 之间", status=400)
    return val


def normalize_gemini_fps(raw: Any) -> float | str | None:
    if raw is None or raw == "":
        return None
    if isinstance(raw, str):
        s = raw.strip().lower()
        if not s:
            return None
        if s == "auto":
            return "auto"
    try:
        val = float(raw)
    except (TypeError, ValueError) as exc:
        raise ApiError("gemini_fps 必须为 'auto' 或 (0, 30] 之间的数字", status=400) from exc
    if not (0.0 < val <= 30.0):
        raise ApiError("gemini_fps 必须为 'auto' 或 (0, 30] 之间的数字", status=400)
    return val


def format_gemini_fps_arg(raw: Any) -> str:
    norm = normalize_gemini_fps(raw)
    if norm == "auto":
        return "auto"
    return f"{float(norm):g}"


def compute_skipped_eval_models(invoked: list[str] | None) -> list[str]:
    inv_set = set(invoked or [])
    return [m for m in KNOWN_EVAL_MODEL_IDS if m not in inv_set]


def build_workflow_cli_preview(
    action: str,
    target: str,
    models: list[str] | None,
    rounds: int | None = 2,
    *,
    gemini_fps: float | str | None = 0.25,
    include_skip_flag: bool = False,
    retry_failures: bool = False,
) -> str:
    parts = ["python3", "VideoQA_Validation_Workflow/workflow.py", action, str(target)]
    if models:
        parts.extend(["--models", ",".join(models)])
    if include_skip_flag and models:
        skipped = compute_skipped_eval_models(models)
        if skipped:
            parts.extend(["--skip-models", ",".join(skipped)])
    if rounds is not None:
        parts.extend(["--rounds", str(int(rounds))])
    if gemini_fps is not None:
        parts.extend(["--gemini-fps", format_gemini_fps_arg(gemini_fps)])
    if action == "resume" and retry_failures:
        parts.append("--retry-failures")
    return " ".join(shlex.quote(p) for p in parts)

RESUMABLE_STATUSES = frozenset({
    "blocked",
    "partial",
    "stopped",
    "received",
    "prepared",
    "awaiting_review_or_completion",
})


class ApiError(Exception):
    """HTTP-mapped error raised by RemoteApiService."""

    def __init__(self, message: str, status: int = 400, extra: dict[str, Any] | None = None) -> None:
        super().__init__(message)
        self.message = message
        self.status = status
        self.extra = extra or {}


def now_iso() -> str:
    return datetime.now(CN_TZ).isoformat(timespec="seconds")


def fmt_mtime(ts: float | None) -> str:
    if not ts:
        return ""
    return datetime.fromtimestamp(ts, CN_TZ).strftime("%Y-%m-%d %H:%M:%S")


def read_json_safe(path: Path) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8-sig"))
    except Exception:
        return None


def atomic_write_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{secrets.token_hex(4)}.tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, path)


def sha256_file(path: Path, chunk_size: int = 1024 * 1024) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        while True:
            buf = fh.read(chunk_size)
            if not buf:
                break
            h.update(buf)
    return h.hexdigest()


def sanitize_zip_name(raw_name: str) -> str:
    base = Path((raw_name or "").replace("\\", "/")).name.strip()
    base = SAFE_FILENAME_RE.sub("_", base).strip(". ")
    if not base or base in (".", ".."):
        raise ApiError("文件名不能为空", status=400)
    if not base.lower().endswith(".zip"):
        raise ApiError("仅支持上传 .zip 文件", status=400)
    if len(base.encode("utf-8")) > 200:
        stem = Path(base).stem[:80]
        base = f"{stem}.zip"
    return base


def normalize_sha256(raw: Any) -> str | None:
    if raw is None:
        return None
    val = str(raw).strip().lower()
    if not val:
        return None
    if not SHA256_RE.match(val):
        raise ApiError("sha256 必须是 64 位十六进制字符串", status=400)
    return val


def normalize_batch_tag(raw: Any) -> str | None:
    if raw is None:
        return None
    val = str(raw).strip()
    if not val:
        return None
    if not BATCH_TAG_RE.match(val):
        raise ApiError("batch_tag 仅支持 1-80 位字母、数字及 ._:@/-", status=400)
    return val


def parse_optional_bool(raw: Any, default: bool | None = None) -> bool | None:
    if raw is None:
        return default
    if isinstance(raw, bool):
        return raw
    if isinstance(raw, (int, float)):
        return bool(raw)
    s = str(raw).strip().lower()
    if s in ("1", "true", "yes", "on"):
        return True
    if s in ("0", "false", "no", "off"):
        return False
    return default


def extract_video_id_from_name(name: str) -> str | None:
    stem = Path(name).stem
    m = re.search(r"_(\d{2,5})$", stem)
    if m:
        return m.group(1)
    m = re.match(r"^(\d{2,5})_", stem)
    if m:
        return m.group(1)
    m = VIDEO_ID_RE.search(stem)
    return m.group(1) if m else None


def parse_chunk_offset(
    query: dict[str, list[str]],
    headers: Any,
    content_length: int,
    expected_total_size: int,
) -> int | None:
    """Parse optional chunk byte offset from query, X-Chunk-Offset, or Content-Range."""
    if "offset" in query and query["offset"]:
        try:
            return int(query["offset"][0].strip())
        except ValueError as exc:
            raise ApiError("offset 参数必须为整数", status=400) from exc

    hdr_offset = (headers.get("X-Chunk-Offset") or "").strip()
    if hdr_offset:
        try:
            return int(hdr_offset)
        except ValueError as exc:
            raise ApiError("X-Chunk-Offset 必须为整数", status=400) from exc

    cr = (headers.get("Content-Range") or "").strip()
    if cr:
        m = CONTENT_RANGE_RE.match(cr)
        if not m:
            raise ApiError(f"Content-Range 格式无效: {cr}", status=400)
        start, end, total_str = int(m.group(1)), int(m.group(2)), m.group(3)
        if end < start:
            raise ApiError("Content-Range 结束偏移小于起始偏移", status=400)
        if end - start + 1 != content_length:
            raise ApiError(
                f"Content-Range 长度 ({end - start + 1}) 与 Content-Length ({content_length}) 不一致",
                status=400,
            )
        if total_str != "*" and int(total_str) != expected_total_size:
            raise ApiError(
                f"Content-Range 总大小 ({total_str}) 与初始化大小 ({expected_total_size}) 不一致",
                status=400,
            )
        return start

    return None


def merge_byte_ranges(ranges: list[list[int]] | list[tuple[int, int]], start: int, end: int) -> list[list[int]]:
    """Insert [start, end) into sorted merged half-open byte intervals."""
    if end <= start:
        return [[int(a), int(b)] for a, b in ranges]
    items = sorted([[int(a), int(b)] for a, b in ranges] + [[int(start), int(end)]])
    merged: list[list[int]] = []
    for a, b in items:
        if not merged or a > merged[-1][1]:
            merged.append([a, b])
        elif b > merged[-1][1]:
            merged[-1][1] = b
    return merged


def ranges_total_bytes(ranges: list[list[int]]) -> int:
    return sum(max(0, int(b) - int(a)) for a, b in ranges)


def is_complete_ranges(ranges: list[list[int]], total_size: int) -> bool:
    if total_size == 0:
        return True
    return len(ranges) == 1 and int(ranges[0][0]) == 0 and int(ranges[0][1]) == total_size


def preallocate_part_file(part_path: Path, total_size: int) -> None:
    """Pre-allocate a sparse file of exact total_size for parallel os.pwrite chunking."""
    fd = os.open(str(part_path), os.O_CREAT | os.O_RDWR | os.O_TRUNC, 0o644)
    try:
        os.ftruncate(fd, total_size)
    finally:
        os.close(fd)


def pwrite_stream(part_path: Path, rfile: BinaryIO, offset: int, content_length: int) -> int:
    """Stream content_length bytes from rfile directly into part_path at offset via os.pwrite.

    Thread-safe across non-overlapping chunks without holding a Python file lock during I/O.
    """
    fd = os.open(str(part_path), os.O_RDWR)
    written = 0
    remaining = content_length
    pos = offset
    try:
        while remaining > 0:
            buf = rfile.read(min(remaining, 1024 * 1024))
            if not buf:
                break
            view = memoryview(buf)
            sent = 0
            while sent < len(buf):
                n = os.pwrite(fd, view[sent:], pos + sent)
                if n <= 0:
                    raise OSError("os.pwrite returned 0 bytes")
                sent += n
            written += len(buf)
            pos += len(buf)
            remaining -= len(buf)
    finally:
        os.close(fd)
    return written


def _load_review_helpers(workflow_dir: Path) -> tuple[Any, Any]:
    """Import english_card and rubric_digest directly from VideoQA_Validation_Workflow."""
    review_dir = str((workflow_dir / "production" / "review").resolve())
    if review_dir not in sys.path:
        sys.path.insert(0, review_dir)
    from build_review import rubric_digest  # type: ignore[import-not-found]
    from import_edits import english_card  # type: ignore[import-not-found]
    return english_card, rubric_digest


@dataclass(frozen=True)
class VqaZipValidation:
    video_id: str
    video_title: str
    member_count: int
    uncompressed_bytes: int
    has_qc_report: bool


def validate_vqa_zip_strict(zip_path: Path, workflow_dir: Path) -> VqaZipValidation:
    """Extraction-free strict validation matching receive.py + run.py binding rules.

    Explicitly imposes NO 200 MiB compressed-size limit (only 20 GiB uncompressed).
    """
    english_card, rubric_digest = _load_review_helpers(workflow_dir)

    try:
        with zipfile.ZipFile(zip_path, "r") as zf:
            infos = zf.infolist()
            total_uncompressed = 0
            file_paths: dict[PurePosixPath, zipfile.ZipInfo] = {}
            for info in infos:
                p = PurePosixPath(info.filename)
                if (
                    p.is_absolute()
                    or ".." in p.parts
                    or "\\" in info.filename
                    or stat.S_ISLNK(info.external_attr >> 16)
                ):
                    raise ApiError(f"ZIP 含不安全路径或符号链接: {info.filename}", status=400)
                total_uncompressed += info.file_size
                if not info.is_dir():
                    file_paths[p] = info

            if total_uncompressed > MAX_UNCOMPRESSED_BYTES:
                raise ApiError("ZIP 解压后体积超过 20 GiB 上限", status=400)

            bad_member = zf.testzip()
            if bad_member is not None:
                raise ApiError(f"ZIP 成员损坏（CRC 校验失败）: {bad_member}", status=400)

            bilingual_paths = [
                p for p in file_paths
                if p.name == "questions.bilingual.json" and "__MACOSX" not in p.parts
            ]
            if len(bilingual_paths) != 1:
                raise ApiError(
                    f"ZIP 必须包含恰好 1 份 questions.bilingual.json，当前找到 {len(bilingual_paths)} 份",
                    status=400,
                )

            card_path = bilingual_paths[0]
            review_dir = card_path.parent
            required = ("video.mp4", "questions.json", "audit.production.json")
            missing = [name for name in required if (review_dir / name) not in file_paths]
            if missing:
                raise ApiError(f"同层缺少必需文件: {', '.join(missing)}", status=400)

            video_info = file_paths[review_dir / "video.mp4"]
            if video_info.file_size <= 0:
                raise ApiError("video.mp4 为空文件", status=400)

            try:
                card_bytes = zf.read(file_paths[card_path])
                card = json.loads(card_bytes.decode("utf-8-sig"))
            except Exception as exc:
                raise ApiError(f"questions.bilingual.json 解析失败: {exc}", status=400) from exc

            video_id = str(card.get("video_id") or "").strip()
            if not video_id or not SAFE_VIDEO_ID_RE.match(video_id):
                raise ApiError(f"video_id 非法或为空: {video_id!r}", status=400)

            try:
                en_bytes = zf.read(file_paths[review_dir / "questions.json"])
                en_card = json.loads(en_bytes.decode("utf-8-sig"))
            except Exception as exc:
                raise ApiError(f"questions.json 解析失败: {exc}", status=400) from exc

            try:
                projected = english_card(card)
            except Exception as exc:
                raise ApiError(f"questions.bilingual.json 结构异常: {exc}", status=400) from exc

            if en_card != projected:
                raise ApiError(
                    "questions.json 与 questions.bilingual.json 英文投影不一致，请同步保存后重新打包",
                    status=400,
                )

            try:
                audit_bytes = zf.read(file_paths[review_dir / "audit.production.json"])
                audit = json.loads(audit_bytes.decode("utf-8-sig"))
            except Exception as exc:
                raise ApiError(f"audit.production.json 解析失败: {exc}", status=400) from exc

            language = audit.get("language_review") or {}
            expected_card_sha = hashlib.sha256(card_bytes).hexdigest()
            try:
                expected_rubric_sha = rubric_digest(audit)
            except Exception as exc:
                raise ApiError(f"audit.production.json 评分规范结构异常: {exc}", status=400) from exc

            expected = {
                "reviewed_card_sha256": expected_card_sha,
                "reviewed_rubric_sha256": expected_rubric_sha,
            }
            missing_bind = [k for k in expected if not language.get(k)]
            mismatched_bind = [k for k, v in expected.items() if language.get(k) and language[k] != v]
            if missing_bind or mismatched_bind:
                parts = []
                if missing_bind:
                    parts.append("缺少字段: " + ", ".join(missing_bind))
                if mismatched_bind:
                    parts.append("指纹不匹配: " + ", ".join(mismatched_bind))
                raise ApiError(
                    "audit.production.json language_review 绑定校验失败（" + "；".join(parts) + "）",
                    status=400,
                )

            qc_reports = [
                p for p in file_paths
                if p.name == "qc-report.md" and "__MACOSX" not in p.parts
            ]
            return VqaZipValidation(
                video_id=video_id,
                video_title=str(card.get("video_title") or ""),
                member_count=len(infos),
                uncompressed_bytes=total_uncompressed,
                has_qc_report=len(qc_reports) == 1,
            )
    except ApiError:
        raise
    except zipfile.BadZipFile as exc:
        raise ApiError("ZIP 文件损坏或格式无效", status=400) from exc
    except Exception as exc:
        raise ApiError(f"读取或校验 ZIP 失败: {exc}", status=400) from exc


def find_existing_file_by_sha256(directory: Path, sha256: str, size_bytes: int | None = None) -> Path | None:
    if not sha256 or not directory.is_dir():
        return None
    for candidate in sorted(directory.iterdir()):
        if not candidate.is_file() or candidate.name.startswith(".") or not candidate.name.lower().endswith(".zip"):
            continue
        try:
            if size_bytes is not None and candidate.stat().st_size != size_bytes:
                continue
            if sha256_file(candidate) == sha256:
                return candidate
        except OSError:
            continue
    return None


def resolve_safe_inbox_path(inbox_dir: Path, safe_name: str, sha256: str, size_bytes: int) -> tuple[Path, bool]:
    """Resolve non-overwriting destination path in inbox/.

    - Reuses an existing ZIP with identical SHA-256 & size.
    - Never overwrites an existing file with a different SHA-256; appends timestamp + short hash.
    """
    inbox_dir.mkdir(parents=True, exist_ok=True)
    exact = find_existing_file_by_sha256(inbox_dir, sha256, size_bytes)
    if exact is not None:
        return exact, True

    candidate = inbox_dir / safe_name
    if not candidate.exists():
        return candidate, False

    stem = candidate.stem
    suffix = candidate.suffix or ".zip"
    stamp = datetime.now(CN_TZ).strftime("%Y%m%d_%H%M%S")
    dest = inbox_dir / f"{stem}__{stamp}_{sha256[:8]}{suffix}"
    counter = 1
    while dest.exists():
        dest = inbox_dir / f"{stem}__{stamp}_{sha256[:8]}_{counter}{suffix}"
        counter += 1
    return dest, False


def list_active_workflow_processes(workflow_dir: Path) -> list[dict[str, Any]]:
    """Inspect /proc for active `workflow.py start|resume` processes targeting workflow_dir."""
    proc_root = Path("/proc")
    if not proc_root.is_dir():
        return []
    wf_path_str = str(workflow_dir.resolve())
    active: list[dict[str, Any]] = []
    for entry in proc_root.iterdir():
        if not entry.name.isdigit():
            continue
        try:
            raw_cmd = (entry / "cmdline").read_bytes()
            if not raw_cmd:
                continue
            parts = [p.decode("utf-8", errors="ignore") for p in raw_cmd.split(b"\x00") if p]
            if not any(p == "workflow.py" or p.endswith("/workflow.py") for p in parts):
                continue
            if not any(arg in ("start", "resume") for arg in parts):
                continue
            try:
                cwd = os.readlink(entry / "cwd")
                if cwd != wf_path_str and not any(wf_path_str in p for p in parts):
                    continue
            except OSError:
                pass
            active.append({
                "pid": int(entry.name),
                "argv": parts,
                "cmd": " ".join(parts),
            })
        except OSError:
            continue
    return active


class RemoteQueueStore:
    """SQLite persistence for API-submitted tasks and batch_tag associations."""

    def __init__(self, db_path: Path) -> None:
        self.db_path = db_path
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._init_db()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path), timeout=30.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA busy_timeout=30000")
        return conn

    def _init_db(self) -> None:
        with self._lock, self._connect() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS tasks (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    action TEXT NOT NULL,
                    target TEXT NOT NULL,
                    sha256 TEXT,
                    video_id TEXT,
                    original_filename TEXT,
                    saved_filename TEXT,
                    batch_tag TEXT,
                    retry_failures INTEGER NOT NULL DEFAULT 0,
                    status TEXT NOT NULL,
                    workflow_job_id TEXT,
                    pid INTEGER,
                    log_path TEXT,
                    error TEXT,
                    created_at TEXT NOT NULL,
                    started_at TEXT,
                    finished_at TEXT,
                    updated_at TEXT NOT NULL,
                    eval_models TEXT,
                    eval_rounds INTEGER,
                    cli_command TEXT
                );
                CREATE INDEX IF NOT EXISTS idx_tasks_status ON tasks(status);
                CREATE INDEX IF NOT EXISTS idx_tasks_sha256 ON tasks(sha256);
                CREATE INDEX IF NOT EXISTS idx_tasks_wf_job ON tasks(workflow_job_id);
                CREATE INDEX IF NOT EXISTS idx_tasks_batch_tag ON tasks(batch_tag);

                CREATE TABLE IF NOT EXISTS batch_links (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    batch_tag TEXT NOT NULL,
                    sha256 TEXT,
                    workflow_job_id TEXT,
                    task_id INTEGER,
                    created_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_batch_links_tag ON batch_links(batch_tag);
                CREATE INDEX IF NOT EXISTS idx_batch_links_sha ON batch_links(sha256);
                CREATE INDEX IF NOT EXISTS idx_batch_links_wf ON batch_links(workflow_job_id);
                """
            )
            existing_cols = {
                str(r["name"])
                for r in conn.execute("PRAGMA table_info(tasks)").fetchall()
            }
            for col_name, col_type in (
                ("eval_models", "TEXT"),
                ("eval_rounds", "INTEGER"),
                ("eval_gemini_fps", "REAL"),
                ("cli_command", "TEXT"),
            ):
                if col_name not in existing_cols:
                    conn.execute(f"ALTER TABLE tasks ADD COLUMN {col_name} {col_type}")

    @staticmethod
    def _parse_stored_models(raw: Any) -> list[str] | None:
        if raw is None or raw == "":
            return None
        if isinstance(raw, list):
            return [str(x).strip() for x in raw if str(x).strip()] or None
        s = str(raw).strip()
        if not s:
            return None
        if s.startswith("["):
            try:
                parsed = json.loads(s)
                if isinstance(parsed, list):
                    return [str(x).strip() for x in parsed if str(x).strip()] or None
            except Exception:
                pass
        parts = [p.strip() for p in re.split(r"[,\s]+", s) if p.strip()]
        return parts or None

    @staticmethod
    def _encode_stored_models(models: list[str] | None) -> str | None:
        if not models:
            return None
        return json.dumps(list(models), ensure_ascii=False)

    @staticmethod
    def _row_to_dict(row: sqlite3.Row | None) -> dict[str, Any] | None:
        if row is None:
            return None
        d = dict(row)
        d["task_id"] = f"task_{d['id']}"
        d["retry_failures"] = bool(d.get("retry_failures"))
        d["eval_models"] = RemoteQueueStore._parse_stored_models(d.get("eval_models"))
        er = d.get("eval_rounds")
        d["eval_rounds"] = int(er) if er is not None and str(er).strip() != "" else None
        egf = d.get("eval_gemini_fps")
        if egf is None or str(egf).strip() == "":
            d["eval_gemini_fps"] = None
        elif str(egf).strip().lower() == "auto":
            d["eval_gemini_fps"] = "auto"
        else:
            d["eval_gemini_fps"] = float(egf)
        return d

    def link_batch(
        self,
        batch_tag: str | None,
        *,
        sha256: str | None = None,
        workflow_job_id: str | None = None,
        task_id: int | None = None,
    ) -> None:
        if not batch_tag:
            return
        with self._lock, self._connect() as conn:
            existing = conn.execute(
                """
                SELECT id FROM batch_links
                WHERE batch_tag = ?
                  AND COALESCE(sha256, '') = COALESCE(?, '')
                  AND COALESCE(workflow_job_id, '') = COALESCE(?, '')
                  AND COALESCE(task_id, -1) = COALESCE(?, -1)
                LIMIT 1
                """,
                (batch_tag, sha256, workflow_job_id, task_id),
            ).fetchone()
            if existing is None:
                conn.execute(
                    """
                    INSERT INTO batch_links(batch_tag, sha256, workflow_job_id, task_id, created_at)
                    VALUES (?, ?, ?, ?, ?)
                    """,
                    (batch_tag, sha256, workflow_job_id, task_id, now_iso()),
                )

    def enqueue_start(
        self,
        *,
        target: str,
        sha256: str,
        video_id: str,
        original_filename: str,
        saved_filename: str,
        batch_tag: str | None,
        eval_models: list[str] | None = None,
        eval_rounds: int | None = None,
        eval_gemini_fps: float | str | None = None,
        cli_command: str | None = None,
    ) -> tuple[dict[str, Any], bool]:
        with self._lock, self._connect() as conn:
            row = conn.execute(
                """
                SELECT * FROM tasks
                WHERE sha256 = ? AND status IN ('queued', 'running')
                ORDER BY id DESC LIMIT 1
                """,
                (sha256,),
            ).fetchone()
            if row is not None:
                task = self._row_to_dict(row)
                assert task is not None
                self.link_batch(batch_tag, sha256=sha256, workflow_job_id=task.get("workflow_job_id"), task_id=task["id"])
                return task, False

            ts = now_iso()
            cur = conn.execute(
                """
                INSERT INTO tasks(
                    action, target, sha256, video_id, original_filename, saved_filename,
                    batch_tag, retry_failures, status, created_at, updated_at,
                    eval_models, eval_rounds, eval_gemini_fps, cli_command
                ) VALUES ('start', ?, ?, ?, ?, ?, ?, 0, 'queued', ?, ?, ?, ?, ?, ?)
                """,
                (
                    target,
                    sha256,
                    video_id,
                    original_filename,
                    saved_filename,
                    batch_tag,
                    ts,
                    ts,
                    self._encode_stored_models(eval_models),
                    eval_rounds,
                    eval_gemini_fps,
                    cli_command,
                ),
            )
            tid = int(cur.lastrowid)
            if batch_tag:
                conn.execute(
                    "INSERT INTO batch_links(batch_tag, sha256, workflow_job_id, task_id, created_at) VALUES (?, ?, NULL, ?, ?)",
                    (batch_tag, sha256, tid, ts),
                )
            row = conn.execute("SELECT * FROM tasks WHERE id = ?", (tid,)).fetchone()
            task = self._row_to_dict(row)
            assert task is not None
            return task, True

    def enqueue_resume(
        self,
        *,
        workflow_job_id: str,
        sha256: str | None,
        video_id: str | None,
        saved_filename: str | None,
        batch_tag: str | None,
        retry_failures: bool = False,
        eval_models: list[str] | None = None,
        eval_rounds: int | None = None,
        eval_gemini_fps: float | str | None = None,
        cli_command: str | None = None,
    ) -> tuple[dict[str, Any], bool]:
        with self._lock, self._connect() as conn:
            row = conn.execute(
                """
                SELECT * FROM tasks
                WHERE workflow_job_id = ? AND status IN ('queued', 'running')
                ORDER BY id DESC LIMIT 1
                """,
                (workflow_job_id,),
            ).fetchone()
            if row is not None:
                task = self._row_to_dict(row)
                assert task is not None
                self.link_batch(batch_tag, sha256=sha256, workflow_job_id=workflow_job_id, task_id=task["id"])
                return task, False

            ts = now_iso()
            cur = conn.execute(
                """
                INSERT INTO tasks(
                    action, target, sha256, video_id, original_filename, saved_filename,
                    batch_tag, retry_failures, status, workflow_job_id, created_at, updated_at,
                    eval_models, eval_rounds, eval_gemini_fps, cli_command
                ) VALUES ('resume', ?, ?, ?, ?, ?, ?, ?, 'queued', ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    workflow_job_id,
                    sha256,
                    video_id,
                    saved_filename,
                    saved_filename,
                    batch_tag,
                    1 if retry_failures else 0,
                    workflow_job_id,
                    ts,
                    ts,
                    self._encode_stored_models(eval_models),
                    eval_rounds,
                    eval_gemini_fps,
                    cli_command,
                ),
            )
            tid = int(cur.lastrowid)
            if batch_tag:
                conn.execute(
                    "INSERT INTO batch_links(batch_tag, sha256, workflow_job_id, task_id, created_at) VALUES (?, ?, ?, ?, ?)",
                    (batch_tag, sha256, workflow_job_id, tid, ts),
                )
            row = conn.execute("SELECT * FROM tasks WHERE id = ?", (tid,)).fetchone()
            task = self._row_to_dict(row)
            assert task is not None
            return task, True

    def pop_next_queued(self) -> dict[str, Any] | None:
        with self._lock, self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                "SELECT * FROM tasks WHERE status = 'queued' ORDER BY id ASC LIMIT 1"
            ).fetchone()
            if row is None:
                return None
            ts = now_iso()
            cur = conn.execute(
                "UPDATE tasks SET status = 'running', started_at = ?, updated_at = ? WHERE id = ? AND status = 'queued'",
                (ts, ts, row["id"]),
            )
            if cur.rowcount != 1:
                return None
            updated = conn.execute("SELECT * FROM tasks WHERE id = ?", (row["id"],)).fetchone()
            return self._row_to_dict(updated)

    def count_tasks_by_status(self) -> dict[str, int]:
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                "SELECT status, COUNT(*) AS c FROM tasks GROUP BY status"
            ).fetchall()
            return {str(r["status"]): int(r["c"] or 0) for r in rows}

    def update_task(self, numeric_id: int, **fields: Any) -> dict[str, Any] | None:
        if not fields:
            return self.get_task(numeric_id)
        allowed = {
            "status", "workflow_job_id", "pid", "log_path", "error",
            "started_at", "finished_at", "video_id",
            "eval_models", "eval_rounds", "eval_gemini_fps", "cli_command",
        }
        clean = {k: v for k, v in fields.items() if k in allowed}
        if "eval_models" in clean and isinstance(clean["eval_models"], (list, tuple)):
            clean["eval_models"] = self._encode_stored_models(list(clean["eval_models"]))
        clean["updated_at"] = now_iso()
        cols = ", ".join(f"{k} = ?" for k in clean)
        vals = list(clean.values()) + [numeric_id]
        with self._lock, self._connect() as conn:
            conn.execute(f"UPDATE tasks SET {cols} WHERE id = ?", vals)
            if clean.get("workflow_job_id"):
                conn.execute(
                    "UPDATE batch_links SET workflow_job_id = ? WHERE task_id = ? AND (workflow_job_id IS NULL OR workflow_job_id = '')",
                    (clean["workflow_job_id"], numeric_id),
                )
            row = conn.execute("SELECT * FROM tasks WHERE id = ?", (numeric_id,)).fetchone()
            return self._row_to_dict(row)

    def pause_queued_tasks(self) -> int:
        with self._lock, self._connect() as conn:
            ts = now_iso()
            cur = conn.execute(
                "UPDATE tasks SET status = 'paused', updated_at = ? WHERE status = 'queued'",
                (ts,),
            )
            return int(cur.rowcount or 0)

    def resume_paused_tasks(
        self,
        *,
        eval_models: list[str] | None = None,
        eval_rounds: int | None = None,
        eval_gemini_fps: float | str | None = None,
        apply_config: bool = True,
        task_ids: list[int] | None = None,
    ) -> list[dict[str, Any]]:
        ts = now_iso()
        enc_models = self._encode_stored_models(eval_models) if apply_config else None
        resumed: list[dict[str, Any]] = []
        with self._lock, self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            if task_ids:
                clean_ids = sorted({int(i) for i in task_ids})
                placeholders = ",".join("?" for _ in clean_ids)
                rows = conn.execute(
                    f"SELECT * FROM tasks WHERE status = 'paused' AND id IN ({placeholders}) ORDER BY id ASC",
                    clean_ids,
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM tasks WHERE status = 'paused' ORDER BY id ASC"
                ).fetchall()
            for r in rows:
                tid = int(r["id"])
                if apply_config:
                    target_name = Path(str(r["target"] or "")).name or str(r["target"] or "")
                    cmd_preview = build_workflow_cli_preview(
                        str(r["action"] or "start"),
                        target_name,
                        eval_models,
                        eval_rounds,
                        gemini_fps=eval_gemini_fps,
                        retry_failures=bool(r["retry_failures"]),
                    )
                    conn.execute(
                        """
                        UPDATE tasks
                        SET status = 'queued', eval_models = ?, eval_rounds = ?, eval_gemini_fps = ?, cli_command = ?, updated_at = ?
                        WHERE id = ? AND status = 'paused'
                        """,
                        (enc_models, eval_rounds, eval_gemini_fps, cmd_preview, ts, tid),
                    )
                else:
                    conn.execute(
                        "UPDATE tasks SET status = 'queued', updated_at = ? WHERE id = ? AND status = 'paused'",
                        (ts, tid),
                    )
                updated = conn.execute("SELECT * FROM tasks WHERE id = ?", (tid,)).fetchone()
                if updated is not None:
                    d = self._row_to_dict(updated)
                    if d is not None:
                        resumed.append(d)
        return resumed

    def mark_stale_running_interrupted(
        self,
        *,
        only_task_ids: list[int] | None = None,
        skip_alive_pids: bool = True,
    ) -> int:
        with self._lock, self._connect() as conn:
            ts = now_iso()
            rows = conn.execute("SELECT id, pid FROM tasks WHERE status = 'running'").fetchall()
            allowed_ids = set(int(x) for x in only_task_ids) if only_task_ids is not None else None
            stale_ids: list[int] = []
            for r in rows:
                tid = int(r["id"])
                if allowed_ids is not None and tid not in allowed_ids:
                    continue
                pid = r["pid"]
                if skip_alive_pids and pid is not None:
                    try:
                        pid_int = int(pid)
                        if pid_int > 0 and Path(f"/proc/{pid_int}").exists():
                            continue
                    except (TypeError, ValueError, OSError):
                        pass
                stale_ids.append(tid)
            if not stale_ids:
                return 0
            placeholders = ",".join("?" for _ in stale_ids)
            cur = conn.execute(
                f"""
                UPDATE tasks
                SET status = 'interrupted', finished_at = COALESCE(finished_at, ?), updated_at = ?,
                    error = COALESCE(error, '服务重启前运行中的任务已标记为中断，可检查 job 状态或触发 resume')
                WHERE status = 'running' AND id IN ({placeholders})
                """,
                [ts, ts, *stale_ids],
            )
            return int(cur.rowcount or 0)

    def get_task(self, numeric_id: int) -> dict[str, Any] | None:
        with self._lock, self._connect() as conn:
            row = conn.execute("SELECT * FROM tasks WHERE id = ?", (numeric_id,)).fetchone()
            return self._row_to_dict(row)

    def latest_task_for_sha256(self, sha256: str) -> dict[str, Any] | None:
        with self._lock, self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM tasks WHERE sha256 = ? AND status != 'deleted' ORDER BY id DESC LIMIT 1",
                (sha256,),
            ).fetchone()
            return self._row_to_dict(row)

    def latest_task_for_workflow_job(self, workflow_job_id: str) -> dict[str, Any] | None:
        with self._lock, self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM tasks WHERE workflow_job_id = ? AND status != 'deleted' ORDER BY id DESC LIMIT 1",
                (workflow_job_id,),
            ).fetchone()
            return self._row_to_dict(row)

    def list_all_tasks(self, *, include_deleted: bool = False) -> list[dict[str, Any]]:
        with self._lock, self._connect() as conn:
            if include_deleted:
                rows = conn.execute("SELECT * FROM tasks ORDER BY id DESC").fetchall()
            else:
                rows = conn.execute("SELECT * FROM tasks WHERE status != 'deleted' ORDER BY id DESC").fetchall()
            return [self._row_to_dict(r) for r in rows if r is not None]  # type: ignore[misc]

    def find_matching_tasks(
        self,
        *,
        video_id: str | None = None,
        workflow_job_ids: set[str] | None = None,
        filenames: set[str] | None = None,
    ) -> list[dict[str, Any]]:
        wf_set = {str(x).strip() for x in (workflow_job_ids or set()) if str(x).strip()}
        fn_set = {str(x).strip() for x in (filenames or set()) if str(x).strip()}
        vid_clean = str(video_id or "").strip()
        if not vid_clean and not wf_set and not fn_set:
            return []
        matched: list[dict[str, Any]] = []
        with self._lock, self._connect() as conn:
            rows = conn.execute("SELECT * FROM tasks WHERE status != 'deleted' ORDER BY id ASC").fetchall()
            for r in rows:
                d = self._row_to_dict(r)
                if not d:
                    continue
                if (
                    (vid_clean and str(d.get("video_id") or "").strip() == vid_clean)
                    or (wf_set and str(d.get("workflow_job_id") or "").strip() in wf_set)
                    or (fn_set and str(d.get("saved_filename") or "").strip() in fn_set)
                    or (fn_set and str(d.get("original_filename") or "").strip() in fn_set)
                ):
                    matched.append(d)
        return matched

    def mark_tasks_deleted(
        self,
        task_ids: list[int],
        *,
        reason: str = "已移入回收站",
    ) -> list[dict[str, Any]]:
        clean_ids = sorted({int(i) for i in task_ids})
        if not clean_ids:
            return []
        snapshots: list[dict[str, Any]] = []
        ts = now_iso()
        with self._lock, self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            for tid in clean_ids:
                row = conn.execute("SELECT * FROM tasks WHERE id = ?", (tid,)).fetchone()
                if row is None:
                    continue
                d = self._row_to_dict(row)
                if not d or d["status"] == "deleted":
                    continue
                snapshots.append(d)
                conn.execute(
                    """
                    UPDATE tasks
                    SET status = 'deleted', finished_at = COALESCE(finished_at, ?), updated_at = ?,
                        error = COALESCE(NULLIF(error, ''), ?)
                    WHERE id = ?
                    """,
                    (ts, ts, reason, tid),
                )
        return snapshots

    def queue_position(self, numeric_id: int) -> int:
        with self._lock, self._connect() as conn:
            row = conn.execute("SELECT status FROM tasks WHERE id = ?", (numeric_id,)).fetchone()
            if not row or row["status"] != "queued":
                return 0
            pos_row = conn.execute(
                "SELECT COUNT(*) AS c FROM tasks WHERE status = 'queued' AND id <= ?",
                (numeric_id,),
            ).fetchone()
            return int(pos_row["c"]) if pos_row else 0

    def get_batch_tags_for(
        self,
        *,
        workflow_job_id: str | None = None,
        sha256: str | None = None,
        task_id: int | None = None,
    ) -> list[str]:
        tags: list[str] = []
        with self._lock, self._connect() as conn:
            clauses = []
            params: list[Any] = []
            if workflow_job_id:
                clauses.append("workflow_job_id = ?")
                params.append(workflow_job_id)
            if sha256:
                clauses.append("sha256 = ?")
                params.append(sha256)
            if task_id is not None:
                clauses.append("task_id = ?")
                params.append(task_id)
            if not clauses:
                return []
            where = " OR ".join(clauses)
            for r in conn.execute(f"SELECT DISTINCT batch_tag FROM batch_links WHERE {where} ORDER BY id ASC", params):
                if r["batch_tag"] and r["batch_tag"] not in tags:
                    tags.append(r["batch_tag"])
            for r in conn.execute(f"SELECT DISTINCT batch_tag FROM tasks WHERE batch_tag IS NOT NULL AND ({where.replace('task_id', 'id')}) ORDER BY id ASC", params):
                if r["batch_tag"] and r["batch_tag"] not in tags:
                    tags.append(r["batch_tag"])
        return tags

    def lookup_batch_members(self, batch_tag: str) -> tuple[set[str], set[str], set[int]]:
        """Return (workflow_job_ids, sha256s, task_ids) linked to batch_tag."""
        wf_ids: set[str] = set()
        shas: set[str] = set()
        tids: set[int] = set()
        with self._lock, self._connect() as conn:
            for r in conn.execute(
                "SELECT workflow_job_id, sha256, task_id FROM batch_links WHERE batch_tag = ?",
                (batch_tag,),
            ):
                if r["workflow_job_id"]:
                    wf_ids.add(r["workflow_job_id"])
                if r["sha256"]:
                    shas.add(r["sha256"])
                if r["task_id"] is not None:
                    tids.add(int(r["task_id"]))
            for r in conn.execute(
                "SELECT id, workflow_job_id, sha256 FROM tasks WHERE batch_tag = ?",
                (batch_tag,),
            ):
                tids.add(int(r["id"]))
                if r["workflow_job_id"]:
                    wf_ids.add(r["workflow_job_id"])
                if r["sha256"]:
                    shas.add(r["sha256"])
        return wf_ids, shas, tids


def probe_worker_lock(lock_path: Path) -> dict[str, Any]:
    """Check whether the decoupled vqa-worker daemon holds its exclusive lock."""
    info: dict[str, Any] = {
        "running": False,
        "pid": None,
        "started_at": None,
        "max_workers": None,
        "max_total_workflows": None,
        "slot_poll_sec": None,
    }
    if not lock_path.is_file():
        return info
    try:
        with lock_path.open("rb") as fh:
            try:
                fcntl.flock(fh.fileno(), fcntl.LOCK_SH | fcntl.LOCK_NB)
            except BlockingIOError:
                info["running"] = True
            else:
                fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
                return info
    except OSError:
        return info

    try:
        raw = json.loads(lock_path.read_text(encoding="utf-8", errors="replace") or "{}")
        if isinstance(raw, dict):
            for k in ("pid", "started_at", "max_workers", "max_total_workflows", "slot_poll_sec"):
                if k in raw:
                    info[k] = raw[k]
    except Exception:
        pass
    return info


class RemoteApiService:
    """Facade for chunked upload, queue dispatch, job inspection, resume, and result download."""

    def __init__(
        self,
        *,
        project_root: Path,
        workflow_dir: Path,
        db_path: Path | None = None,
        log_dir: Path | None = None,
        worker_lock_path: Path | None = None,
        runtime_config_path: Path | None = None,
        python_bin: str | None = None,
        max_workers: int | None = None,
        max_total_workflows: int | None = None,
        slot_poll_sec: float = 5.0,
        start_dispatcher: bool = True,
        reconcile_stale: bool = True,
        on_limits_changed: Any = None,
        notify_feishu: bool | None = None,
    ) -> None:
        self.project_root = project_root.resolve()
        self.workflow_dir = workflow_dir.resolve()
        self.inbox_dir = self.workflow_dir / "inbox"
        self.jobs_dir = self.workflow_dir / "jobs"
        self.results_dir = self.workflow_dir / "results"
        self.upload_tmp_dir = self.inbox_dir / ".dashboard_upload_tmp"
        self.log_dir = (log_dir or (self.project_root / "dashboard" / "logs")).resolve()
        self.db_path = (db_path or (self.project_root / "dashboard" / "remote_jobs.db")).resolve()
        self.eval_config_path = (self.db_path.parent / "eval_config.json").resolve()
        self.worker_lock_path = (worker_lock_path or (self.db_path.parent / "worker.lock")).resolve()
        self.runtime_config_path = (runtime_config_path or (self.db_path.parent / "worker_runtime.json")).resolve()
        self._eval_cfg_lock = threading.RLock()
        self._runtime_cfg_mtime: float | None = None
        self._child_env_overrides: dict[str, str] = {}
        self._reconcile_stale = bool(reconcile_stale)
        self._on_limits_changed = on_limits_changed

        venv_py = self.project_root / ".venv" / "bin" / "python"
        self.python_bin = python_bin or (str(venv_py) if venv_py.is_file() else sys.executable)

        self.max_total_workflows = max(
            1,
            int(max_total_workflows if max_total_workflows is not None else os.environ.get("VQA_MAX_TOTAL_WORKFLOWS", "3")),
        )
        default_workers = min(2, self.max_total_workflows)
        self.max_workers = max(
            1,
            min(
                self.max_total_workflows,
                int(max_workers if max_workers is not None else os.environ.get("VQA_REMOTE_MAX_WORKERS", str(default_workers))),
            ),
        )
        self.slot_poll_sec = max(0.5, float(slot_poll_sec))

        if notify_feishu is None:
            env_nf = os.environ.get("VQA_REMOTE_NOTIFY_FEISHU", "true").strip().lower()
            self.notify_feishu = env_nf in ("1", "true", "yes", "on")
        else:
            self.notify_feishu = notify_feishu

        self.store = RemoteQueueStore(self.db_path)

        self._uploads_lock = threading.RLock()
        self._chunk_locks: dict[str, threading.Lock] = {}
        self._uploads: dict[str, dict[str, Any]] = {}
        self._load_persisted_uploads()

        self._stop_event = threading.Event()
        self._wake_event = threading.Event()
        self._active_lock = threading.Lock()
        self._active_workers = 0
        self._active_procs: dict[int, subprocess.Popen[bytes]] = {}
        self._dispatcher: threading.Thread | None = None
        self._started_at = now_iso()

        self.reload_runtime_limits(force=True, notify_cb=False)

        if start_dispatcher:
            self.start_dispatcher(reconcile_stale=self._reconcile_stale)

    def reload_runtime_limits(self, *, force: bool = False, notify_cb: bool = True) -> bool:
        """Hot-reload worker concurrency and child env overrides from worker_runtime.json without restart."""
        path = self.runtime_config_path
        try:
            if not path.is_file():
                self._runtime_cfg_mtime = None
                return False
            mtime = path.stat().st_mtime
            if not force and self._runtime_cfg_mtime == mtime:
                return False
            raw = json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            return False
        if not isinstance(raw, dict):
            return False
        self._runtime_cfg_mtime = mtime

        old_mw, old_mt, old_env = self.max_workers, self.max_total_workflows, dict(self._child_env_overrides)
        new_mt = self.max_total_workflows
        new_mw = self.max_workers
        if "max_total_workflows" in raw and raw["max_total_workflows"] is not None:
            try:
                new_mt = max(1, min(32, int(raw["max_total_workflows"])))
            except (TypeError, ValueError):
                pass
        if "max_workers" in raw and raw["max_workers"] is not None:
            try:
                new_mw = max(1, min(new_mt, int(raw["max_workers"])))
            except (TypeError, ValueError):
                pass
        else:
            new_mw = min(new_mw, new_mt)

        new_env: dict[str, str] = {}
        env_map = (
            ("ffmpeg_threads", "VQA_FFMPEG_THREADS"),
            ("gemini_global_concurrency", "VQA_GEMINI_GLOBAL_CONCURRENCY"),
            ("gemini_process_concurrency", "VQA_GEMINI_PROCESS_CONCURRENCY"),
        )
        for key, env_name in env_map:
            if key in raw and raw[key] is not None:
                try:
                    val = int(raw[key])
                    if val >= 1:
                        new_env[env_name] = str(val)
                except (TypeError, ValueError):
                    pass

        with self._active_lock:
            self.max_total_workflows = new_mt
            self.max_workers = new_mw
            self._child_env_overrides = new_env

        changed = (new_mw != old_mw) or (new_mt != old_mt) or (new_env != old_env)
        if changed:
            print(
                f"[WorkerConfig] 热更新并发配置: max_workers={old_mw}->{new_mw}, "
                f"max_total_workflows={old_mt}->{new_mt}, env={new_env}",
                flush=True,
            )
            if notify_cb and callable(self._on_limits_changed):
                try:
                    self._on_limits_changed()
                except Exception:
                    pass
        return changed

    # ------------------------------------------------------------------
    # Dynamic evaluation CLI configuration & queue control
    # ------------------------------------------------------------------
    def _read_workflow_env(self) -> dict[str, str]:
        env = dict(os.environ)
        env_file = self.workflow_dir / ".env.local"
        if env_file.is_file():
            try:
                for line in env_file.read_text(encoding="utf-8", errors="replace").splitlines():
                    stripped = line.strip()
                    if not stripped or stripped.startswith("#"):
                        continue
                    k, sep, v = stripped.removeprefix("export ").partition("=")
                    if sep and k:
                        env[k.strip()] = v.strip().strip("\"'")
            except OSError:
                pass
        return env

    def _default_eval_models_from_workflow(self, env: dict[str, str]) -> list[str]:
        raw = (env.get("SOLVER_MODELS") or "").strip()
        if raw:
            try:
                parsed = normalize_eval_models(raw, allow_empty=True)
                if parsed:
                    return parsed
            except ApiError:
                pass
        settings = read_json_safe(self.workflow_dir / "config" / "settings.json")
        if isinstance(settings, dict) and isinstance(settings.get("execution_models"), list):
            parsed = [str(m).strip() for m in settings["execution_models"] if str(m).strip()]
            if parsed:
                return parsed
        return ["gemini-4-neon", "claude-opus-5-5"]

    def get_eval_config(self) -> dict[str, Any]:
        env = self._read_workflow_env()
        routes_cfg = read_json_safe(self.workflow_dir / "config" / "routes.json")
        routes_cfg = routes_cfg if isinstance(routes_cfg, dict) else {}
        settings_cfg = read_json_safe(self.workflow_dir / "config" / "settings.json")
        settings_cfg = settings_cfg if isinstance(settings_cfg, dict) else {}

        default_gemini_fps = normalize_gemini_fps(settings_cfg.get("gemini_fps")) or 0.25
        with self._eval_cfg_lock:
            saved = read_json_safe(self.eval_config_path) if self.eval_config_path.is_file() else None
            if isinstance(saved, dict) and saved.get("models"):
                models = normalize_eval_models(saved.get("models"), allow_empty=True) or self._default_eval_models_from_workflow(env)
                rounds = normalize_eval_rounds(saved.get("rounds")) or 2
                gemini_fps = normalize_gemini_fps(saved.get("gemini_fps")) if saved.get("gemini_fps") is not None else default_gemini_fps
                updated_at = str(saved.get("updated_at") or "")
                source = "eval_config.json"
            else:
                models = self._default_eval_models_from_workflow(env)
                rounds = 2
                gemini_fps = default_gemini_fps
                updated_at = ""
                source = "workflow_default"
        try:
            opus_frame_fps = float((env.get("SOLVER_FRAME_FPS") or "1.0").strip())
        except ValueError:
            opus_frame_fps = 1.0

        enabled_set = set(models)
        skipped_models = compute_skipped_eval_models(models)

        solver_url = (env.get("SOLVER_BASE_URL") or "").strip()
        solver_protocol = (env.get("SOLVER_PROTOCOL") or "anthropic_messages").strip()
        solver_video_mode = (env.get("SOLVER_VIDEO_MODE") or "image_frames").strip()
        solver_key_present = bool((env.get("SOLVER_API_KEY") or "").strip())
        solver_backup_url = (env.get("SOLVER_BACKUP_BASE_URL") or "").strip() or None
        solver_backup_ready = bool(solver_backup_url and (env.get("SOLVER_BACKUP_API_KEY") or "").strip())

        legacy_key_env = {"ARGON": "NEON_API_KEY", "NEON": "NEON_API_KEY", "CARBON": "GEMINI_API_KEY"}
        legacy_url_env = {"ARGON": "NEON_BASE_URL", "NEON": "NEON_BASE_URL", "CARBON": "GEMINI_BASE_URL"}

        catalog: list[dict[str, Any]] = []
        for item in KNOWN_EVAL_MODELS:
            mid = item["id"]
            role = item["role"]
            rcfg = routes_cfg.get(mid) if isinstance(routes_cfg.get(mid), dict) else {}
            if role == "SOLVER":
                url = solver_url or str(rcfg.get("base_url") or "")
                protocol = solver_protocol
                video_mode = solver_video_mode
                key_present = solver_key_present
                backup_url = solver_backup_url
                backup_ready = solver_backup_ready
            else:
                url = (
                    (env.get(f"{role}_BASE_URL") or "").strip()
                    or (env.get(legacy_url_env.get(role, "")) or "").strip()
                    or str(rcfg.get("base_url") or "")
                )
                key_present = bool(
                    (env.get(f"{role}_API_KEY") or "").strip()
                    or (env.get(legacy_key_env.get(role, "")) or "").strip()
                )
                protocol = str(rcfg.get("protocol") or item["default_protocol"])
                video_mode = str(rcfg.get("video_mode") or item["default_video_mode"])
                backup_url = (env.get(f"{role}_BACKUP_BASE_URL") or "").strip() or None
                backup_ready = bool(backup_url and (env.get(f"{role}_BACKUP_API_KEY") or "").strip())

            catalog.append({
                "id": mid,
                "label": item["label"],
                "short": item["short"],
                "role": role,
                "enabled": mid in enabled_set,
                "protocol": protocol,
                "video_mode": video_mode,
                "url": url,
                "key_present": key_present,
                "backup_url": backup_url,
                "backup_ready": backup_ready,
            })

        judge_url = (
            (env.get("JUDGE_BASE_URL") or "").strip()
            or (env.get("GEMINI_BASE_URL") or "").strip()
            or str(settings_cfg.get("base_url") or "")
        )
        judge_key_present = bool((env.get("JUDGE_API_KEY") or env.get("GEMINI_API_KEY") or "").strip())
        queue_counts = self.store.count_tasks_by_status()

        return {
            "ok": True,
            "source": source,
            "models": models,
            "skipped_models": skipped_models,
            "rounds": rounds,
            "gemini_fps": gemini_fps,
            "opus_frame_fps": opus_frame_fps,
            "updated_at": updated_at,
            "catalog": catalog,
            "judge": {
                "model": str(settings_cfg.get("judge_model") or "qwen3.8-flash"),
                "fallback_model": str(settings_cfg.get("judge_fallback_model") or ""),
                "url": judge_url,
                "key_present": judge_key_present,
            },
            "cli_preview": build_workflow_cli_preview("start", "<zip>", models, rounds, gemini_fps=gemini_fps),
            "cli_preview_with_skip": build_workflow_cli_preview("start", "<zip>", models, rounds, gemini_fps=gemini_fps, include_skip_flag=True),
            "queue_counts": {
                "running": int(queue_counts.get("running", 0)),
                "queued": int(queue_counts.get("queued", 0)),
                "paused": int(queue_counts.get("paused", 0)),
                "completed": int(queue_counts.get("completed", 0)),
                "interrupted": int(queue_counts.get("interrupted", 0)),
                "failed": int(queue_counts.get("failed", 0)),
            },
            "worker": self.get_worker_status(),
        }

    def save_eval_config(self, *, models: Any, rounds: Any = 2, gemini_fps: Any = None) -> dict[str, Any]:
        clean_models = normalize_eval_models(models, allow_empty=False)
        assert clean_models is not None
        clean_rounds = normalize_eval_rounds(rounds) or 2
        clean_gfps = normalize_gemini_fps(gemini_fps) if gemini_fps is not None else (normalize_gemini_fps(self.get_eval_config().get("gemini_fps")) or 0.25)
        doc = {
            "models": clean_models,
            "rounds": clean_rounds,
            "gemini_fps": clean_gfps,
            "updated_at": now_iso(),
        }
        with self._eval_cfg_lock:
            atomic_write_json(self.eval_config_path, doc)
        return self.get_eval_config()

    def pause_queue(self) -> dict[str, Any]:
        affected = self.store.pause_queued_tasks()
        cfg = self.get_eval_config()
        return {
            "ok": True,
            "action": "pause",
            "affected": affected,
            "queue_counts": cfg["queue_counts"],
            "eval_config": cfg,
        }

    def resume_paused_queue(
        self,
        *,
        models: Any = None,
        rounds: Any = None,
        gemini_fps: Any = None,
        apply_current_config: bool = True,
        task_ids: list[int] | None = None,
    ) -> dict[str, Any]:
        cfg = self.get_eval_config()
        eff_models = normalize_eval_models(models, allow_empty=False) if models is not None else cfg["models"]
        eff_rounds = normalize_eval_rounds(rounds) if rounds is not None else int(cfg["rounds"] or 2)
        eff_gfps = normalize_gemini_fps(gemini_fps) if gemini_fps is not None else (normalize_gemini_fps(cfg.get("gemini_fps")) or 0.25)
        if models is not None or rounds is not None or gemini_fps is not None:
            # Persist newly confirmed config so subsequent tasks match
            self.save_eval_config(models=eff_models, rounds=eff_rounds, gemini_fps=eff_gfps)
        resumed = self.store.resume_paused_tasks(
            eval_models=eff_models,
            eval_rounds=eff_rounds,
            eval_gemini_fps=eff_gfps,
            apply_config=bool(apply_current_config or models is not None or rounds is not None or gemini_fps is not None),
            task_ids=task_ids,
        )
        if resumed:
            self.notify_dispatcher()
        fresh_cfg = self.get_eval_config()
        return {
            "ok": True,
            "action": "resume",
            "affected": len(resumed),
            "applied_models": eff_models,
            "applied_rounds": eff_rounds,
            "applied_gemini_fps": eff_gfps,
            "cli_preview": build_workflow_cli_preview("start", "<zip>", eff_models, eff_rounds, gemini_fps=eff_gfps),
            "queue_counts": fresh_cfg["queue_counts"],
            "eval_config": fresh_cfg,
        }

    # ------------------------------------------------------------------
    # Upload session persistence & lifecycle
    # ------------------------------------------------------------------
    def _meta_path(self, upload_id: str) -> Path:
        return self.upload_tmp_dir / f"{upload_id}.meta.json"

    def _part_path(self, upload_id: str) -> Path:
        return self.upload_tmp_dir / f"{upload_id}.part"

    def _load_persisted_uploads(self) -> None:
        if not self.upload_tmp_dir.is_dir():
            return
        now_ts = time.time()
        for meta_file in sorted(self.upload_tmp_dir.glob("*.meta.json")):
            data = read_json_safe(meta_file)
            if not isinstance(data, dict) or not data.get("upload_id"):
                continue
            uid = str(data["upload_id"])
            part = self._part_path(uid)
            created_at = float(data.get("created_at") or 0)
            # Expire abandoned sessions older than 48 hours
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
            self._uploads[uid] = data
            self._chunk_locks[uid] = threading.Lock()

    def _save_upload_meta(self, sess: dict[str, Any]) -> None:
        meta = {
            "upload_id": sess["upload_id"],
            "filename": sess["filename"],
            "size": sess["size"],
            "received": sess["received"],
            "parallel": bool(sess.get("parallel", False)),
            "ranges": sess.get("ranges") or [],
            "sha256": sess.get("sha256"),
            "batch_tag": sess.get("batch_tag"),
            "auto_start": sess.get("auto_start", False),
            "validate_vqa": sess.get("validate_vqa"),
            "created_at": sess["created_at"],
        }
        atomic_write_json(self._meta_path(sess["upload_id"]), meta)

    def _get_session(self, upload_id: str) -> tuple[dict[str, Any], threading.Lock]:
        if not upload_id or "/" in upload_id or ".." in upload_id:
            raise ApiError("上传会话 ID 无效", status=400)
        with self._uploads_lock:
            sess = self._uploads.get(upload_id)
            lock = self._chunk_locks.get(upload_id)
        if not sess or not lock:
            raise ApiError("上传会话不存在或已过期", status=404)
        return sess, lock

    def init_upload(self, payload: dict[str, Any]) -> dict[str, Any]:
        safe_name = sanitize_zip_name(str(payload.get("filename") or ""))
        try:
            total_size = int(payload.get("size") or 0)
        except (TypeError, ValueError) as exc:
            raise ApiError("文件大小必须是整数", status=400) from exc
        if total_size <= 0 or total_size > MAX_UPLOAD_BYTES:
            raise ApiError("文件大小无效（需大于 0 且不超过 10 GiB）", status=400)

        sha256 = normalize_sha256(payload.get("sha256"))
        batch_tag = normalize_batch_tag(payload.get("batch_tag"))
        auto_start = bool(parse_optional_bool(payload.get("auto_start"), default=False))
        resume_if_incomplete = bool(parse_optional_bool(payload.get("resume_if_incomplete"), default=False))
        validate_vqa = parse_optional_bool(payload.get("validate_vqa"), default=None)

        # 1) SHA-256 fast-path deduplication against existing jobs / queue / inbox
        if sha256:
            existing_detail = self._find_job_detail_by_sha256(sha256)
            if existing_detail is not None:
                wf_id = existing_detail.get("workflow_job_id")
                tid_int = self._parse_numeric_task_id(existing_detail.get("task_id"))
                self.store.link_batch(batch_tag, sha256=sha256, workflow_job_id=wf_id, task_id=tid_int)

                resumed = False
                if resume_if_incomplete and existing_detail.get("can_resume") and wf_id:
                    self.resume_job(wf_id, batch_tag=batch_tag)
                    existing_detail = self.get_job_detail(wf_id)
                    resumed = True
                elif batch_tag:
                    # Refresh so batch_tags includes newly linked tag
                    lookup_key = wf_id or existing_detail["job_id"]
                    existing_detail = self.get_job_detail(lookup_key)

                return {
                    "ok": True,
                    "deduplicated": True,
                    "already_exists": True,
                    "upload_required": False,
                    "resumed": resumed,
                    "filename": safe_name,
                    "sha256": sha256,
                    "batch_tag": batch_tag,
                    "job_id": existing_detail["job_id"],
                    "workflow_job_id": existing_detail.get("workflow_job_id"),
                    "task_id": existing_detail.get("task_id"),
                    "video_id": existing_detail.get("video_id"),
                    "status": existing_detail["status"],
                    "raw_state": existing_detail.get("raw_state"),
                    "can_resume": existing_detail.get("can_resume", False),
                    "resume_url": existing_detail.get("resume_url"),
                    "result_available": existing_detail.get("result_available", False),
                    "result_download_url": existing_detail.get("result_download_url"),
                    "status_url": f"/api/job/{existing_detail['job_id']}",
                    "job": existing_detail,
                }

            existing_inbox = find_existing_file_by_sha256(self.inbox_dir, sha256, total_size)
            if existing_inbox is not None:
                vid = extract_video_id_from_name(existing_inbox.name) or ""
                if auto_start:
                    info = validate_vqa_zip_strict(existing_inbox, self.workflow_dir)
                    vid = info.video_id
                    task, _ = self.store.enqueue_start(
                        target=str(existing_inbox),
                        sha256=sha256,
                        video_id=vid,
                        original_filename=safe_name,
                        saved_filename=existing_inbox.name,
                        batch_tag=batch_tag,
                    )
                    self.notify_dispatcher()
                    detail = self.get_job_detail(task["task_id"])
                    return {
                        "ok": True,
                        "deduplicated": True,
                        "already_exists": True,
                        "upload_required": False,
                        "saved_name": existing_inbox.name,
                        "filename": safe_name,
                        "sha256": sha256,
                        "batch_tag": batch_tag,
                        "auto_started": True,
                        "job_id": detail["job_id"],
                        "workflow_job_id": detail.get("workflow_job_id"),
                        "task_id": detail.get("task_id"),
                        "video_id": vid,
                        "status": detail["status"],
                        "raw_state": detail.get("raw_state"),
                        "queue_position": detail.get("queue_position", 0),
                        "can_resume": False,
                        "resume_url": None,
                        "result_available": detail.get("result_available", False),
                        "result_download_url": detail.get("result_download_url"),
                        "status_url": f"/api/job/{detail['job_id']}",
                        "job": detail,
                    }
                return {
                    "ok": True,
                    "deduplicated": True,
                    "already_exists": True,
                    "upload_required": False,
                    "saved_name": existing_inbox.name,
                    "filename": safe_name,
                    "sha256": sha256,
                    "batch_tag": batch_tag,
                    "status": "in_inbox",
                    "path": str(existing_inbox),
                }

        # 2) Create new chunked upload session
        parallel = bool(parse_optional_bool(payload.get("parallel"), default=False))
        self.upload_tmp_dir.mkdir(parents=True, exist_ok=True)
        upload_id = secrets.token_hex(12)
        part_path = self._part_path(upload_id)
        if parallel:
            preallocate_part_file(part_path, total_size)
        else:
            part_path.write_bytes(b"")
        sess: dict[str, Any] = {
            "upload_id": upload_id,
            "filename": safe_name,
            "size": total_size,
            "received": 0,
            "parallel": parallel,
            "ranges": [],
            "sha256": sha256,
            "batch_tag": batch_tag,
            "auto_start": auto_start,
            "validate_vqa": validate_vqa,
            "created_at": time.time(),
        }
        self._save_upload_meta(sess)
        with self._uploads_lock:
            self._uploads[upload_id] = sess
            self._chunk_locks[upload_id] = threading.Lock()

        return {
            "ok": True,
            "upload_id": upload_id,
            "filename": safe_name,
            "size": total_size,
            "upload_required": True,
            "deduplicated": False,
            "already_exists": False,
            "next_offset": 0,
            "parallel": parallel,
            "chunk_max_bytes": MAX_CHUNK_BYTES,
            "batch_tag": batch_tag,
            "auto_start": auto_start,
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
            sess["received"] = actual
            return {
                "ok": True,
                "upload_id": upload_id,
                "filename": sess["filename"],
                "size": sess["size"],
                "received": actual,
                "next_offset": next_off,
                "parallel": bool(sess.get("parallel", False)),
                "ranges": sess.get("ranges") or [],
                "remaining": max(0, sess["size"] - actual),
                "sha256": sess.get("sha256"),
                "batch_tag": sess.get("batch_tag"),
                "auto_start": sess.get("auto_start", False),
                "created_at": fmt_mtime(sess.get("created_at")),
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
                raise ApiError("并行上传模式必须提供 offset / X-Chunk-Offset / Content-Range", status=400)
            if offset < 0 or offset + content_length > sess["size"]:
                raise ApiError(
                    f"分片偏移或范围无效 ({offset}..{offset + content_length} / {sess['size']})",
                    status=400,
                )
            if not part.is_file():
                raise ApiError("上传临时文件已丢失，请重新初始化上传", status=404)
            # Lock-free concurrent network read + os.pwrite at offset!
            written = pwrite_stream(part, rfile, offset, content_length)
            if written != content_length:
                raise ApiError(
                    f"分片传输提前中断：期望 {content_length} B，实际收到 {written} B",
                    status=400,
                )
            with lock:
                sess["ranges"] = merge_byte_ranges(sess.get("ranges") or [], offset, offset + written)
                received = ranges_total_bytes(sess["ranges"])
                sess["received"] = received
                self._save_upload_meta(sess)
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
                raise ApiError("上传临时文件已丢失，请重新初始化上传", status=404)
            current_size = part.stat().st_size
            write_offset = current_size if offset is None else offset

            if write_offset < 0:
                raise ApiError("offset 不能为负数", status=400)
            if write_offset > current_size:
                raise ApiError(
                    f"offset ({write_offset}) 超过当前已接收偏移 ({current_size})，请先从 next_offset 续传",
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
            self._save_upload_meta(sess)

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
        with self._uploads_lock:
            sess = self._uploads.pop(upload_id, None)
            self._chunk_locks.pop(upload_id, None)
        self._part_path(upload_id).unlink(missing_ok=True)
        self._meta_path(upload_id).unlink(missing_ok=True)
        return {"ok": True, "cancelled": sess is not None}

    def complete_upload(self, upload_id: str, payload: dict[str, Any] | None = None) -> dict[str, Any]:
        payload = payload or {}
        sess, lock = self._get_session(upload_id)

        expected_sha = normalize_sha256(payload.get("sha256")) or sess.get("sha256")
        batch_tag = normalize_batch_tag(payload.get("batch_tag")) or sess.get("batch_tag")
        req_models = normalize_eval_models(payload.get("models"), allow_empty=False) if payload.get("models") is not None else None
        req_rounds = normalize_eval_rounds(payload.get("rounds")) if payload.get("rounds") is not None else None
        req_gfps = normalize_gemini_fps(payload.get("gemini_fps")) if payload.get("gemini_fps") is not None else None
        auto_start = parse_optional_bool(payload.get("auto_start"), default=None)
        if auto_start is None:
            auto_start = bool(sess.get("auto_start", False))

        validate_vqa = parse_optional_bool(payload.get("validate_vqa"), default=None)
        if validate_vqa is None:
            validate_vqa = sess.get("validate_vqa")
        if validate_vqa is None:
            # Strict VQA validation is mandatory whenever auto_start=True; legacy UI without auto_start keeps basic ZIP check
            validate_vqa = bool(auto_start)

        part = self._part_path(upload_id)
        meta = self._meta_path(upload_id)

        with lock:
            with self._uploads_lock:
                self._uploads.pop(upload_id, None)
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

                with part.open("rb") as fh:
                    magic = fh.read(4)
                if magic not in (b"PK\x03\x04", b"PK\x05\x06", b"PK\x07\x08"):
                    raise ApiError("不是有效的 ZIP 文件（文件头校验失败）", status=400)

                actual_sha = sha256_file(part)
                if expected_sha and actual_sha != expected_sha:
                    raise ApiError(
                        f"SHA-256 校验失败：实际 {actual_sha} != 预期 {expected_sha}",
                        status=400,
                    )

                vqa_info: VqaZipValidation | None = None
                if validate_vqa:
                    vqa_info = validate_vqa_zip_strict(part, self.workflow_dir)

                # Check if an existing job or active task already owns this exact SHA-256
                existing_detail = self._find_job_detail_by_sha256(actual_sha)
                if existing_detail is not None:
                    part.unlink(missing_ok=True)
                    meta.unlink(missing_ok=True)
                    wf_id = existing_detail.get("workflow_job_id")
                    tid_int = self._parse_numeric_task_id(existing_detail.get("task_id"))
                    self.store.link_batch(batch_tag, sha256=actual_sha, workflow_job_id=wf_id, task_id=tid_int)
                    if batch_tag:
                        existing_detail = self.get_job_detail(wf_id or existing_detail["job_id"])
                    return {
                        "ok": True,
                        "deduplicated": True,
                        "saved_name": existing_detail.get("input_filename") or sess["filename"],
                        "original_filename": sess["filename"],
                        "size": actual_size,
                        "sha256": actual_sha,
                        "video_id": existing_detail.get("video_id") or (vqa_info.video_id if vqa_info else None),
                        "batch_tag": batch_tag,
                        "auto_started": False,
                        "job_id": existing_detail["job_id"],
                        "workflow_job_id": existing_detail.get("workflow_job_id"),
                        "task_id": existing_detail.get("task_id"),
                        "status": existing_detail["status"],
                        "raw_state": existing_detail.get("raw_state"),
                        "can_resume": existing_detail.get("can_resume", False),
                        "resume_url": existing_detail.get("resume_url"),
                        "result_available": existing_detail.get("result_available", False),
                        "result_download_url": existing_detail.get("result_download_url"),
                        "status_url": f"/api/job/{existing_detail['job_id']}",
                        "job": existing_detail,
                    }

                dest, reused_file = resolve_safe_inbox_path(
                    self.inbox_dir, sess["filename"], actual_sha, actual_size
                )
                if reused_file:
                    part.unlink(missing_ok=True)
                else:
                    os.chmod(part, 0o600)
                    shutil.move(str(part), str(dest))
                meta.unlink(missing_ok=True)

                resp: dict[str, Any] = {
                    "ok": True,
                    "deduplicated": reused_file,
                    "saved_name": dest.name,
                    "original_filename": sess["filename"],
                    "size": actual_size,
                    "sha256": actual_sha,
                    "path": str(dest),
                    "batch_tag": batch_tag,
                    "auto_started": False,
                }
                if vqa_info is not None:
                    resp["video_id"] = vqa_info.video_id
                    resp["video_title"] = vqa_info.video_title
                    resp["has_qc_report"] = vqa_info.has_qc_report

                if auto_start:
                    video_id = vqa_info.video_id if vqa_info else (extract_video_id_from_name(dest.name) or "")
                    cur_cfg = self.get_eval_config()
                    eff_models = req_models or cur_cfg["models"]
                    eff_rounds = req_rounds or cur_cfg["rounds"]
                    eff_gfps = req_gfps if req_gfps is not None else (normalize_gemini_fps(cur_cfg.get("gemini_fps")) or 0.25)
                    cli_cmd = build_workflow_cli_preview("start", dest.name, eff_models, eff_rounds, gemini_fps=eff_gfps)
                    task, _ = self.store.enqueue_start(
                        target=str(dest),
                        sha256=actual_sha,
                        video_id=video_id,
                        original_filename=sess["filename"],
                        saved_filename=dest.name,
                        batch_tag=batch_tag,
                        eval_models=eff_models,
                        eval_rounds=eff_rounds,
                        eval_gemini_fps=eff_gfps,
                        cli_command=cli_cmd,
                    )
                    self.notify_dispatcher()
                    detail = self.get_job_detail(task["task_id"])
                    resp.update({
                        "auto_started": True,
                        "task_id": detail.get("task_id"),
                        "job_id": detail["job_id"],
                        "workflow_job_id": detail.get("workflow_job_id"),
                        "status": detail["status"],
                        "raw_state": detail.get("raw_state"),
                        "queue_position": detail.get("queue_position", 0),
                        "status_url": f"/api/job/{detail['job_id']}",
                        "result_available": detail.get("result_available", False),
                        "result_download_url": detail.get("result_download_url"),
                        "job": detail,
                    })

                return resp
            except Exception:
                part.unlink(missing_ok=True)
                meta.unlink(missing_ok=True)
                raise

    # ------------------------------------------------------------------
    # Bounded host-aware workflow dispatcher
    # ------------------------------------------------------------------
    def start_dispatcher(self, *, reconcile_stale: bool | None = None) -> None:
        should_reconcile = self._reconcile_stale if reconcile_stale is None else bool(reconcile_stale)
        if should_reconcile:
            self.store.mark_stale_running_interrupted(skip_alive_pids=True)
        if self._dispatcher and self._dispatcher.is_alive():
            return
        self._stop_event.clear()
        self._dispatcher = threading.Thread(
            target=self._dispatch_loop,
            name="vqa-remote-dispatcher",
            daemon=True,
        )
        self._dispatcher.start()
        self._wake_event.set()

    def stop_dispatcher(self, *, terminate_children: bool = False, wait_timeout: float = 8.0) -> None:
        self._stop_event.set()
        self._wake_event.set()
        if self._dispatcher and self._dispatcher.is_alive():
            self._dispatcher.join(timeout=3.0)
        if terminate_children:
            with self._active_lock:
                procs = list(self._active_procs.items())
            for _, proc in procs:
                if proc.poll() is None:
                    try:
                        proc.terminate()
                    except OSError:
                        pass
            deadline = time.time() + max(0.5, wait_timeout)
            for _, proc in procs:
                rem = max(0.0, deadline - time.time())
                if proc.poll() is None:
                    try:
                        proc.wait(timeout=rem)
                    except subprocess.TimeoutExpired:
                        try:
                            proc.kill()
                        except OSError:
                            pass
            owned_ids = [tid for tid, _ in procs]
            if owned_ids:
                self.store.mark_stale_running_interrupted(only_task_ids=owned_ids, skip_alive_pids=True)

    def get_worker_status(self) -> dict[str, Any]:
        counts = self.store.count_tasks_by_status()
        active_wfs = len(list_active_workflow_processes(self.workflow_dir))
        if self._dispatcher and self._dispatcher.is_alive():
            return {
                "running": True,
                "mode": "embedded",
                "pid": os.getpid(),
                "started_at": self._started_at,
                "max_workers": self.max_workers,
                "max_total_workflows": self.max_total_workflows,
                "slot_poll_sec": self.slot_poll_sec,
                "queued_tasks": counts.get("queued", 0),
                "running_tasks": counts.get("running", 0),
                "active_workflows": active_wfs,
            }
        ext = probe_worker_lock(self.worker_lock_path)
        return {
            "running": bool(ext["running"]),
            "mode": "external",
            "pid": ext.get("pid"),
            "started_at": ext.get("started_at"),
            "max_workers": ext.get("max_workers") or self.max_workers,
            "max_total_workflows": ext.get("max_total_workflows") or self.max_total_workflows,
            "slot_poll_sec": ext.get("slot_poll_sec") or self.slot_poll_sec,
            "queued_tasks": counts.get("queued", 0),
            "running_tasks": counts.get("running", 0),
            "active_workflows": active_wfs,
        }

    def notify_dispatcher(self) -> None:
        self._wake_event.set()

    def _can_launch_more(self) -> bool:
        with self._active_lock:
            if self._active_workers >= self.max_workers:
                return False
        host_active = len(list_active_workflow_processes(self.workflow_dir))
        return host_active < self.max_total_workflows

    def _dispatch_loop(self) -> None:
        while not self._stop_event.is_set():
            self.reload_runtime_limits()
            launched = False
            while not self._stop_event.is_set() and self._can_launch_more():
                task = self.store.pop_next_queued()
                if task is None:
                    break
                with self._active_lock:
                    self._active_workers += 1
                worker = threading.Thread(
                    target=self._run_task,
                    args=(task,),
                    name=f"vqa-remote-worker-{task['id']}",
                    daemon=True,
                )
                worker.start()
                launched = True
                time.sleep(0.5)
            self._wake_event.wait(timeout=1.0 if launched else self.slot_poll_sec)
            self._wake_event.clear()

    def _run_task(self, task: dict[str, Any]) -> None:
        tid = int(task["id"])
        action = task["action"]
        target = task["target"]
        sha = task.get("sha256")
        wf_job_id = task.get("workflow_job_id")
        retry_failures = bool(task.get("retry_failures"))

        try:
            # Before launching `start`, check if a workflow job with this SHA-256 already exists
            if action == "start" and sha:
                existing_wf = self._find_workflow_job_by_sha256(sha)
                if existing_wf is not None:
                    wf_job_id = existing_wf["id"]
                    self.store.update_task(tid, workflow_job_id=wf_job_id)
                    detail = self._build_detail_from_workflow_job(existing_wf, task=self.store.get_task(tid))
                    if detail["status"] in ("result_pass", "result_fail"):
                        self.store.update_task(tid, status="completed", finished_at=now_iso())
                        return
                    action = "resume"
                    target = wf_job_id

            self.log_dir.mkdir(parents=True, exist_ok=True)
            stamp = datetime.now(CN_TZ).strftime("%Y%m%d_%H%M%S")
            log_path = self.log_dir / f"remote_task_{tid}_{stamp}.log"

            cfg = self.get_eval_config()
            eff_models = task.get("eval_models") or cfg["models"]
            eff_rounds = task.get("eval_rounds") or cfg["rounds"]
            eff_gfps = normalize_gemini_fps(task.get("eval_gemini_fps")) if task.get("eval_gemini_fps") is not None else (normalize_gemini_fps(cfg.get("gemini_fps")) or 0.25)

            cmd = [self.python_bin, "-X", "utf8", "-u", str(self.workflow_dir / "workflow.py")]
            if action == "start":
                cmd.extend(["start", target])
            else:
                cmd.extend(["resume", target])
                if retry_failures:
                    cmd.append("--retry-failures")
            if eff_models:
                cmd.extend(["--models", ",".join(eff_models)])
            if eff_rounds is not None:
                cmd.extend(["--rounds", str(int(eff_rounds))])
            if eff_gfps is not None:
                cmd.extend(["--gemini-fps", format_gemini_fps_arg(eff_gfps)])

            target_display = Path(target).name if action == "start" else target
            cli_cmd_display = build_workflow_cli_preview(
                action, target_display, eff_models, eff_rounds, gemini_fps=eff_gfps, retry_failures=retry_failures
            )
            self.store.update_task(
                tid,
                eval_models=eff_models,
                eval_rounds=eff_rounds,
                eval_gemini_fps=eff_gfps,
                cli_command=cli_cmd_display,
            )

            child_env = dict(os.environ)
            with self._active_lock:
                child_env.update(self._child_env_overrides)
            with log_path.open("wb") as log_fh:
                proc = subprocess.Popen(
                    cmd,
                    cwd=str(self.workflow_dir),
                    env=child_env,
                    stdout=log_fh,
                    stderr=subprocess.STDOUT,
                )
                with self._active_lock:
                    self._active_procs[tid] = proc
                self.store.update_task(tid, pid=proc.pid, log_path=str(log_path))

                # Poll briefly while running to bind workflow_job_id as soon as job.json appears
                while proc.poll() is None:
                    if not wf_job_id and sha:
                        found = self._find_workflow_job_by_sha256(sha)
                        if found is not None:
                            wf_job_id = found["id"]
                            self.store.update_task(tid, workflow_job_id=wf_job_id)
                    time.sleep(1.5)

                rc = proc.returncode

            if not wf_job_id and sha:
                found = self._find_workflow_job_by_sha256(sha)
                if found is not None:
                    wf_job_id = found["id"]

            err_msg = None
            stopped_gracefully = self._stop_event.is_set() and rc in (-15, -2, 143, 130)
            if stopped_gracefully:
                final_status = "interrupted"
                err_msg = "vqa-worker 已停止，任务标记为中断（可后续触发 resume 续跑）"
            elif rc == 0:
                final_status = "completed"
            else:
                final_status = "failed"
                tail = ""
                try:
                    lines = log_path.read_text(encoding="utf-8", errors="replace").splitlines()
                    tail = "\n".join(lines[-8:])[:1200]
                except Exception:
                    pass
                err_msg = f"workflow.py exited with code {rc}" + (f": {tail}" if tail else "")

            self.store.update_task(
                tid,
                status=final_status,
                workflow_job_id=wf_job_id,
                finished_at=now_iso(),
                error=err_msg,
            )

            if self.notify_feishu and not stopped_gracefully:
                self._best_effort_notify_feishu(tid, wf_job_id)
        except Exception as exc:
            self.store.update_task(
                tid,
                status="failed",
                finished_at=now_iso(),
                error=f"dispatcher error: {exc}",
            )
        finally:
            with self._active_lock:
                self._active_procs.pop(tid, None)
                self._active_workers = max(0, self._active_workers - 1)
            self.notify_dispatcher()

    def _best_effort_notify_feishu(self, numeric_task_id: int, wf_job_id: str | None) -> None:
        notify_script = self.project_root / "scripts" / "notify_feishu.py"
        feishu_env = self.project_root / "feishu_bridge" / ".env.local"
        if not notify_script.is_file() or not feishu_env.is_file():
            return
        try:
            detail = self.get_job_detail(wf_job_id or f"task_{numeric_task_id}")
            st = detail["status"]
            icon = {"result_pass": "✅", "result_fail": "⚠️", "blocked": "⛔"}.get(st, "ℹ️")
            lines = [
                f"{icon} [远程送测] Gemini 测试更新",
                f"任务 ID: {detail['job_id']}",
                f"视频 ID: {detail.get('video_id') or '-'}",
                f"文件: {detail.get('input_filename') or '-'}",
                f"状态: {st} (raw: {detail.get('raw_state')})",
            ]
            if detail.get("batch_tag"):
                lines.append(f"批次: {detail['batch_tag']}")
            outcome = detail.get("result_outcome")
            if isinstance(outcome, dict) and outcome.get("automatic_round_outcomes"):
                parts = [f"{m}: {r}" for m, r in outcome["automatic_round_outcomes"].items()]
                lines.append("两轮判定: " + " | ".join(parts))
            if detail.get("error"):
                lines.append(f"错误: {str(detail['error'])[:300]}")
            subprocess.run(
                [self.python_bin, "-X", "utf8", str(notify_script), "--text", "\n".join(lines)],
                cwd=str(self.project_root),
                capture_output=True,
                timeout=20,
            )
        except Exception:
            pass

    # ------------------------------------------------------------------
    # Job resolution, inspection, listing, resume, and result download
    # ------------------------------------------------------------------
    @staticmethod
    def _parse_numeric_task_id(raw: Any) -> int | None:
        if raw is None:
            return None
        m = TASK_ID_RE.match(str(raw).strip())
        return int(m.group(1)) if m else None

    def _read_all_workflow_jobs(self) -> dict[str, dict[str, Any]]:
        jobs: dict[str, dict[str, Any]] = {}
        if not self.jobs_dir.is_dir():
            return jobs
        for jfile in sorted(self.jobs_dir.glob("*/job.json")):
            data = read_json_safe(jfile)
            if isinstance(data, dict):
                jid = str(data.get("id") or jfile.parent.name)
                data["id"] = jid
                data["_job_dir"] = jfile.parent
                jobs[jid] = data
        return jobs

    def _find_workflow_job_by_sha256(self, sha256: str) -> dict[str, Any] | None:
        if not sha256 or not self.jobs_dir.is_dir():
            return None
        for jfile in sorted(self.jobs_dir.glob("*/job.json"), reverse=True):
            data = read_json_safe(jfile)
            if isinstance(data, dict) and data.get("input_sha256") == sha256:
                data["id"] = str(data.get("id") or jfile.parent.name)
                data["_job_dir"] = jfile.parent
                return data
        return None

    def _find_job_detail_by_sha256(self, sha256: str) -> dict[str, Any] | None:
        wf = self._find_workflow_job_by_sha256(sha256)
        task = self.store.latest_task_for_sha256(sha256)
        if wf is not None:
            return self._build_detail_from_workflow_job(wf, task=task)
        if task is not None:
            return self._build_detail_from_task_only(task)
        return None

    def _locate_result_zip_for_workflow_job(self, job_data: dict[str, Any]) -> Path | None:
        results_root = self.results_dir.resolve()
        for key in ("result_output", "output"):
            rel = job_data.get(key)
            if not rel:
                continue
            cand = (self.workflow_dir / rel).resolve()
            if str(cand).startswith(str(results_root) + os.sep) and cand.is_file() and cand.suffix.lower() == ".zip":
                return cand
        jid = job_data.get("id") or ""
        if jid and self.results_dir.is_dir():
            matches = sorted(self.results_dir.glob(f"*_{jid}_*_results.zip"), key=lambda p: p.stat().st_mtime, reverse=True)
            for cand in matches:
                rcand = cand.resolve()
                if str(rcand).startswith(str(results_root) + os.sep) and rcand.is_file():
                    return rcand
        return None

    def _build_detail_from_workflow_job(
        self,
        job_data: dict[str, Any],
        *,
        task: dict[str, Any] | None = None,
        active_procs: list[dict[str, Any]] | None = None,
        include_result_sha256: bool = True,
    ) -> dict[str, Any]:
        jdir: Path = job_data["_job_dir"]
        jid: str = job_data["id"]
        fname: str = str(job_data.get("input_filename") or "")
        sha: str = str(job_data.get("input_sha256") or "")

        if task is None:
            task = self.store.latest_task_for_workflow_job(jid)
            if task is None and sha:
                task = self.store.latest_task_for_sha256(sha)

        if active_procs is None:
            active_procs = list_active_workflow_processes(self.workflow_dir)

        active_cmds = " ".join(p["cmd"] for p in active_procs)
        proc_running = bool(
            (jid and jid in active_cmds)
            or (fname and fname in active_cmds)
        )

        # Parse plan / summary / records
        run_name = str(job_data.get("run_directory") or "run")
        run_dir = jdir / run_name
        plans = list((run_dir / "results").glob("*/plan.json")) if (run_dir / "results").is_dir() else []
        models_summary: dict[str, list[dict[str, Any]]] = {}
        total_calls = 0
        ok_calls = 0
        running_calls = 0
        error_calls = 0
        last_activity = jdir.stat().st_mtime if jdir.exists() else 0.0
        video_id = ""

        if plans:
            pdir = plans[0].parent
            plan = read_json_safe(plans[0]) or {}
            video_id = str(plan.get("video_id") or "")
            summary = read_json_safe(pdir / "summary.json") or {}
            recs = read_json_safe(pdir / "records.json") or {}
            if (pdir / "records.json").is_file():
                last_activity = max(last_activity, (pdir / "records.json").stat().st_mtime)

            exec_models = set(
                job_data.get("execution_models")
                or (plan.get("config") or {}).get("active_models")
                or plan.get("models")
                or ["gemini-4-argon", "gemini-4-neon"]
            )
            for m in summary.get("models", []):
                mname = m.get("model")
                if mname not in exec_models:
                    continue
                m_rounds = []
                for r in m.get("rounds", []):
                    rno = r.get("round")
                    insts = [i for u in r.get("units", []) for i in u.get("instances", [])]
                    if rno and rno > 2 and not any(i["call_id"] in recs for i in insts):
                        continue
                    c = Counter()
                    for i in insts:
                        rec = recs.get(i["call_id"], {})
                        st = rec.get("status", "pending")
                        if st == "ok":
                            v = (i.get("grade") or {}).get("verdict", "ungraded")
                            c[f"ok:{v}"] += 1
                            ok_calls += 1
                        elif st == "running":
                            c["running"] += 1
                            running_calls += 1
                        elif st == "error":
                            c["error"] += 1
                            error_calls += 1
                        else:
                            c["pending"] += 1
                        total_calls += 1
                    m_rounds.append({
                        "round": rno,
                        "total": len(insts),
                        "done": c["ok:correct"] + c["ok:incorrect"] + c["ok:ungraded"],
                        "correct": c["ok:correct"],
                        "incorrect": c["ok:incorrect"],
                        "ungraded": c["ok:ungraded"],
                        "running": c["running"],
                        "error": c["error"],
                        "pending": c["pending"],
                        "auto_outcome": r.get("auto_outcome"),
                    })
                models_summary[mname] = m_rounds

        # Title & fallback video_id from received questions.json
        video_title = ""
        review_rel = job_data.get("review_folder")
        q_candidates = []
        if review_rel:
            q_candidates.append(jdir / review_rel / "questions.json")
        q_candidates.append(jdir / "received" / "review" / "questions.json")
        for qjson in q_candidates:
            if qjson.is_file():
                qdoc = read_json_safe(qjson)
                if isinstance(qdoc, dict):
                    video_title = str(qdoc.get("video_title") or "")
                    if not video_id and qdoc.get("video_id"):
                        video_id = str(qdoc["video_id"])
                    break
        if not video_id:
            outcome_vid = (job_data.get("result_outcome") or {}).get("video_id")
            video_id = str(outcome_vid or (task or {}).get("video_id") or extract_video_id_from_name(fname) or "")

        # Result archive (covers BOTH result_pass AND result_fail, including raw_state=difficulty_failed)
        result_zip = self._locate_result_zip_for_workflow_job(job_data)
        result_outcome = job_data.get("result_outcome")
        if result_zip is not None and not isinstance(result_outcome, dict):
            try:
                with zipfile.ZipFile(result_zip, "r") as zf:
                    if "evaluation.json" in zf.namelist():
                        result_outcome = json.loads(zf.read("evaluation.json").decode("utf-8"))
            except Exception:
                pass

        raw_state = str(job_data.get("state") or "unknown")
        outcome_status = (result_outcome or {}).get("status") if isinstance(result_outcome, dict) else None

        # Canonical status normalization
        queue_pos = 0
        if task and task["status"] == "queued":
            queue_pos = self.store.queue_position(int(task["id"]))

        if outcome_status == "pass" and result_zip is not None:
            status = "result_pass"
        elif outcome_status == "fail" and result_zip is not None:
            status = "result_fail"
        elif raw_state in ("result_pass", "result_fail"):
            status = raw_state
        elif proc_running or running_calls > 0 or (task and task["status"] == "running"):
            status = "running"
        elif queue_pos > 0:
            status = "queued"
        else:
            status = raw_state

        result_available = result_zip is not None and result_zip.is_file()
        result_size = result_zip.stat().st_size if result_available and result_zip else None
        result_sha = sha256_file(result_zip) if (result_available and result_zip and include_result_sha256) else None

        can_resume = (
            status in RESUMABLE_STATUSES
            and not proc_running
            and queue_pos == 0
            and not (task and task["status"] in ("queued", "running"))
        )

        batch_tags = self.store.get_batch_tags_for(
            workflow_job_id=jid,
            sha256=sha or None,
            task_id=int(task["id"]) if task else None,
        )
        primary_batch = (task.get("batch_tag") if task else None) or (batch_tags[-1] if batch_tags else None)

        pct = int(round(ok_calls / total_calls * 100)) if total_calls else (100 if status in ("result_pass", "result_fail") else 0)
        err = job_data.get("error") or (task.get("error") if task and status not in ("result_pass", "result_fail", "running", "queued") else None)

        return {
            "job_id": jid,
            "workflow_job_id": jid,
            "task_id": task["task_id"] if task else None,
            "batch_tag": primary_batch,
            "batch_tags": batch_tags,
            "sha256": sha,
            "input_filename": fname,
            "original_filename": (task.get("original_filename") if task else None) or fname,
            "video_id": video_id,
            "video_title": video_title,
            "status": status,
            "raw_state": raw_state,
            "queue_position": queue_pos,
            "active_process": proc_running,
            "execution_models": job_data.get("execution_models") or [],
            "invoked_models": job_data.get("invoked_models") or job_data.get("execution_models") or (task.get("eval_models") if task else []) or [],
            "skipped_models": job_data.get("skipped_models") if isinstance(job_data.get("skipped_models"), list) else compute_skipped_eval_models(job_data.get("invoked_models") or job_data.get("execution_models") or []),
            "target_rounds": job_data.get("target_rounds") or (task.get("eval_rounds") if task else None) or 2,
            "cli_command": job_data.get("cli_command") or (task.get("cli_command") if task else None),
            "models": models_summary,
            "progress": {
                "ok_calls": ok_calls,
                "total_calls": total_calls,
                "running_calls": running_calls,
                "error_calls": error_calls,
                "percent": pct,
            },
            "result_outcome": result_outcome,
            "result_available": result_available,
            "result_filename": result_zip.name if result_available and result_zip else None,
            "result_size": result_size,
            "result_sha256": result_sha,
            "result_download_url": f"/api/job/{jid}/result.zip" if result_available else None,
            "can_resume": can_resume,
            "resume_url": f"/api/job/{jid}/resume" if can_resume else None,
            "error": err,
            "created_at": task["created_at"] if task else fmt_mtime(jdir.stat().st_ctime if jdir.exists() else None),
            "updated_at": task["updated_at"] if task else fmt_mtime(last_activity),
            "last_activity": fmt_mtime(last_activity),
            "_sort_ts": last_activity,
        }

    def _build_detail_from_task_only(self, task: dict[str, Any]) -> dict[str, Any]:
        # If workflow_job_id is now present or detectable by sha256, upgrade automatically
        wf_id = task.get("workflow_job_id")
        if wf_id:
            jfile = self.jobs_dir / wf_id / "job.json"
            if jfile.is_file():
                jdata = read_json_safe(jfile)
                if isinstance(jdata, dict):
                    jdata["id"] = str(jdata.get("id") or wf_id)
                    jdata["_job_dir"] = jfile.parent
                    return self._build_detail_from_workflow_job(jdata, task=task)
        elif task.get("sha256"):
            found = self._find_workflow_job_by_sha256(task["sha256"])
            if found is not None:
                self.store.update_task(int(task["id"]), workflow_job_id=found["id"])
                task = self.store.get_task(int(task["id"])) or task
                return self._build_detail_from_workflow_job(found, task=task)

        t_status = task["status"]
        queue_pos = self.store.queue_position(int(task["id"])) if t_status == "queued" else 0
        if t_status == "queued":
            canonical = "queued"
        elif t_status == "running":
            canonical = "running"
        elif t_status in ("failed", "interrupted"):
            canonical = "blocked"
        else:
            canonical = t_status

        batch_tags = self.store.get_batch_tags_for(
            sha256=task.get("sha256"),
            task_id=int(task["id"]),
        )
        primary_batch = task.get("batch_tag") or (batch_tags[-1] if batch_tags else None)
        tid_str = task["task_id"]

        return {
            "job_id": tid_str,
            "workflow_job_id": None,
            "task_id": tid_str,
            "batch_tag": primary_batch,
            "batch_tags": batch_tags,
            "sha256": task.get("sha256") or "",
            "input_filename": task.get("saved_filename") or "",
            "original_filename": task.get("original_filename") or task.get("saved_filename") or "",
            "video_id": task.get("video_id") or "",
            "video_title": "",
            "status": canonical,
            "raw_state": t_status,
            "queue_position": queue_pos,
            "active_process": t_status == "running",
            "execution_models": task.get("eval_models") or [],
            "invoked_models": task.get("eval_models") or [],
            "skipped_models": compute_skipped_eval_models(task.get("eval_models")) if task.get("eval_models") else [],
            "target_rounds": task.get("eval_rounds") or 2,
            "cli_command": task.get("cli_command"),
            "models": {},
            "progress": {
                "ok_calls": 0,
                "total_calls": 0,
                "running_calls": 0,
                "error_calls": 0,
                "percent": 0,
            },
            "result_outcome": None,
            "result_available": False,
            "result_filename": None,
            "result_size": None,
            "result_sha256": None,
            "result_download_url": None,
            "can_resume": False,
            "resume_url": None,
            "error": task.get("error"),
            "created_at": task.get("created_at") or "",
            "updated_at": task.get("updated_at") or "",
            "last_activity": task.get("updated_at") or task.get("created_at") or "",
            "_sort_ts": time.time(),
        }

    def get_job_detail(self, identifier: str, *, include_result_sha256: bool = True) -> dict[str, Any]:
        ident = (identifier or "").strip()
        if not ident or "/" in ident or ".." in ident:
            raise ApiError("job_id 无效", status=400)

        # 1) Exact workflow job directory
        jfile = self.jobs_dir / ident / "job.json"
        if jfile.is_file():
            jdata = read_json_safe(jfile)
            if isinstance(jdata, dict):
                jdata["id"] = str(jdata.get("id") or ident)
                jdata["_job_dir"] = jfile.parent
                detail = self._build_detail_from_workflow_job(jdata, include_result_sha256=include_result_sha256)
                detail.pop("_sort_ts", None)
                return detail

        # 2) Queue task_id (task_<N> or <N>)
        num_tid = self._parse_numeric_task_id(ident)
        if num_tid is not None:
            task = self.store.get_task(num_tid)
            if task is not None:
                detail = self._build_detail_from_task_only(task)
                detail.pop("_sort_ts", None)
                return detail

        # 3) Full 64-hex sha256
        if SHA256_RE.match(ident):
            detail = self._find_job_detail_by_sha256(ident.lower())
            if detail is not None:
                detail.pop("_sort_ts", None)
                return detail

        raise ApiError(f"未找到任务: {ident}", status=404)

    def list_jobs(
        self,
        *,
        batch_tag: str | None = None,
        status: str | None = None,
        video_id: str | None = None,
        sha256: str | None = None,
        limit: int = 200,
    ) -> dict[str, Any]:
        limit = max(1, min(1000, int(limit)))
        clean_tag = normalize_batch_tag(batch_tag) if batch_tag else None
        clean_sha = normalize_sha256(sha256) if sha256 else None
        clean_status = (status or "").strip() or None
        clean_vid = (video_id or "").strip() or None

        active_procs = list_active_workflow_processes(self.workflow_dir)
        wf_jobs = self._read_all_workflow_jobs()
        tasks = self.store.list_all_tasks()

        batch_wf_ids: set[str] = set()
        batch_shas: set[str] = set()
        batch_tids: set[int] = set()
        if clean_tag:
            batch_wf_ids, batch_shas, batch_tids = self.store.lookup_batch_members(clean_tag)

        # Deduplicate tasks by workflow_job_id (keep latest task per workflow job / sha256)
        task_by_wf: dict[str, dict[str, Any]] = {}
        task_by_sha: dict[str, dict[str, Any]] = {}
        orphan_tasks: list[dict[str, Any]] = []

        for t in tasks:
            wf_id = t.get("workflow_job_id")
            t_sha = t.get("sha256")
            if wf_id and wf_id in wf_jobs:
                task_by_wf.setdefault(wf_id, t)
            elif t_sha:
                # Try matching to workflow job by sha256
                matched_wf = next((j for j in wf_jobs.values() if j.get("input_sha256") == t_sha), None)
                if matched_wf is not None:
                    task_by_wf.setdefault(matched_wf["id"], t)
                else:
                    if t_sha not in task_by_sha:
                        task_by_sha[t_sha] = t
                        orphan_tasks.append(t)
            else:
                orphan_tasks.append(t)

        items: list[dict[str, Any]] = []

        for jid, jdata in wf_jobs.items():
            t = task_by_wf.get(jid)
            if clean_tag:
                j_sha = jdata.get("input_sha256") or ""
                if (
                    jid not in batch_wf_ids
                    and j_sha not in batch_shas
                    and (t is None or int(t["id"]) not in batch_tids)
                ):
                    continue
            if clean_sha and jdata.get("input_sha256") != clean_sha:
                continue
            detail = self._build_detail_from_workflow_job(
                jdata,
                task=t,
                active_procs=active_procs,
                include_result_sha256=False,
            )
            items.append(detail)

        for t in orphan_tasks:
            if clean_tag:
                t_sha = t.get("sha256") or ""
                if int(t["id"]) not in batch_tids and t_sha not in batch_shas:
                    continue
            if clean_sha and t.get("sha256") != clean_sha:
                continue
            items.append(self._build_detail_from_task_only(t))

        if clean_vid:
            items = [it for it in items if it.get("video_id") == clean_vid]
        if clean_status:
            items = [it for it in items if it.get("status") == clean_status]

        items.sort(key=lambda x: (x.get("_sort_ts", 0), x.get("created_at", "")), reverse=True)
        summary = Counter(it["status"] for it in items)
        sliced = items[:limit]
        for it in sliced:
            it.pop("_sort_ts", None)

        return {
            "ok": True,
            "count": len(sliced),
            "total": len(items),
            "filters": {
                "batch_tag": clean_tag,
                "status": clean_status,
                "video_id": clean_vid,
                "sha256": clean_sha,
            },
            "summary": dict(summary),
            "host_concurrency": {
                "active_workflow_processes": len(active_procs),
                "max_total_workflows": self.max_total_workflows,
                "remote_max_workers": self.max_workers,
            },
            "jobs": sliced,
        }

    def locate_result_zip(self, identifier: str) -> tuple[Path, dict[str, Any]]:
        detail = self.get_job_detail(identifier, include_result_sha256=True)
        wf_id = detail.get("workflow_job_id")
        if not wf_id:
            raise ApiError(
                f"任务 {detail['job_id']} 尚未生成结果归档（当前状态: {detail['status']}）",
                status=409,
                extra={"status": detail["status"], "job_id": detail["job_id"]},
            )
        jfile = self.jobs_dir / wf_id / "job.json"
        jdata = read_json_safe(jfile) if jfile.is_file() else None
        if not isinstance(jdata, dict):
            raise ApiError(f"任务元数据缺失: {wf_id}", status=404)
        jdata["id"] = str(jdata.get("id") or wf_id)
        jdata["_job_dir"] = jfile.parent

        result_zip = self._locate_result_zip_for_workflow_job(jdata)
        if result_zip is None or not result_zip.is_file():
            raise ApiError(
                f"任务 {wf_id} 结果包尚未归档（当前状态: {detail['status']}）",
                status=409,
                extra={"status": detail["status"], "job_id": wf_id},
            )
        return result_zip, detail

    def resume_job(
        self,
        identifier: str,
        *,
        retry_failures: bool = False,
        batch_tag: str | None = None,
        models: Any = None,
        rounds: Any = None,
        gemini_fps: Any = None,
    ) -> dict[str, Any]:
        clean_tag = normalize_batch_tag(batch_tag) if batch_tag else None
        req_models = normalize_eval_models(models, allow_empty=False) if models is not None else None
        req_rounds = normalize_eval_rounds(rounds) if rounds is not None else None
        req_gfps = normalize_gemini_fps(gemini_fps) if gemini_fps is not None else None
        detail = self.get_job_detail(identifier, include_result_sha256=False)
        wf_id = detail.get("workflow_job_id")

        if detail["status"] in ("result_pass", "result_fail") and detail.get("result_available"):
            return {
                "ok": True,
                "action": "none",
                "already_finished": True,
                "job_id": detail["job_id"],
                "workflow_job_id": wf_id,
                "status": detail["status"],
                "result_download_url": detail.get("result_download_url"),
                "job": detail,
            }

        if detail["status"] in ("queued", "running"):
            return {
                "ok": True,
                "action": "none",
                "already_active": True,
                "job_id": detail["job_id"],
                "workflow_job_id": wf_id,
                "task_id": detail.get("task_id"),
                "status": detail["status"],
                "queue_position": detail.get("queue_position", 0),
                "job": detail,
            }

        if not wf_id:
            raise ApiError(
                f"任务 {detail['job_id']} 尚未创建 workflow 任务目录，无法 resume（请重新上传或检查日志）",
                status=409,
            )

        cli_cmd = build_workflow_cli_preview(
            "resume", wf_id, req_models, req_rounds, gemini_fps=req_gfps, retry_failures=bool(retry_failures)
        ) if (req_models or req_rounds or req_gfps is not None) else None
        task, created = self.store.enqueue_resume(
            workflow_job_id=wf_id,
            sha256=detail.get("sha256") or None,
            video_id=detail.get("video_id") or None,
            saved_filename=detail.get("input_filename") or None,
            batch_tag=clean_tag or detail.get("batch_tag"),
            retry_failures=bool(retry_failures),
            eval_models=req_models,
            eval_rounds=req_rounds,
            eval_gemini_fps=req_gfps,
            cli_command=cli_cmd,
        )
        if created:
            self.notify_dispatcher()

        refreshed = self.get_job_detail(wf_id, include_result_sha256=False)
        return {
            "ok": True,
            "action": "resume",
            "queued": True,
            "task_id": task["task_id"],
            "job_id": refreshed["job_id"],
            "workflow_job_id": wf_id,
            "status": refreshed["status"],
            "queue_position": refreshed.get("queue_position", 0),
            "status_url": f"/api/job/{wf_id}",
            "job": refreshed,
        }
