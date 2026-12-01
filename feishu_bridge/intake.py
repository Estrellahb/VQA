"""File intake, sanitization, SHA-256 deduplication, and VQA ZIP pre-validation."""
from __future__ import annotations

from dataclasses import dataclass
import datetime as dt
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import stat
from typing import BinaryIO, Iterable
import zipfile


CN_TZ = dt.timezone(dt.timedelta(hours=8))
MAX_UNCOMPRESSED_BYTES = 20 * 1024**3
SAFE_VIDEO_ID_RE = re.compile(r"^[A-Za-z0-9_-]+$")
UNSAFE_FILENAME_CHARS_RE = re.compile(r'[\x00-\x1f<>:"/\\|?*]+')


@dataclass(frozen=True)
class ZipInspection:
    is_valid_zip: bool
    is_vqa_package: bool
    video_id: str = ""
    has_qc_report: bool = False
    reason: str = ""
    member_count: int = 0
    uncompressed_bytes: int = 0


def sanitize_filename(name: str, fallback: str = "file.bin") -> str:
    raw = (name or "").replace("\\", "/").split("/")[-1].strip()
    cleaned = UNSAFE_FILENAME_CHARS_RE.sub("_", raw).strip(" .")
    if not cleaned or cleaned in (".", ".."):
        cleaned = fallback
    if len(cleaned.encode("utf-8")) > 200:
        stem = Path(cleaned).stem[:40]
        suffix = Path(cleaned).suffix[:20]
        cleaned = f"{stem}{suffix}" or fallback
    return cleaned


def sha256_file(path: Path, chunk_size: int = 1024 * 1024) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        while True:
            chunk = fh.read(chunk_size)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


def stream_to_temp_with_sha256(
    src: BinaryIO,
    temp_path: Path,
    chunk_size: int = 1024 * 1024,
) -> tuple[str, int]:
    """Stream binary file-like object to temp_path while computing SHA-256."""
    temp_path.parent.mkdir(parents=True, exist_ok=True)
    hasher = hashlib.sha256()
    total = 0
    with temp_path.open("wb") as dst:
        while True:
            chunk = src.read(chunk_size)
            if not chunk:
                break
            dst.write(chunk)
            hasher.update(chunk)
            total += len(chunk)
        dst.flush()
        os.fsync(dst.fileno())
    return hasher.hexdigest(), total


def inspect_reviewer_zip(zip_path: Path) -> ZipInspection:
    """Fast, extraction-free check matching VideoQA_Validation_Workflow/validation/receive.py rules."""
    try:
        with zipfile.ZipFile(zip_path, "r") as zf:
            infos = zf.infolist()
            total_size = 0
            file_paths: dict[PurePosixPath, zipfile.ZipInfo] = {}
            for info in infos:
                p = PurePosixPath(info.filename)
                if (
                    p.is_absolute()
                    or ".." in p.parts
                    or "\\" in info.filename
                    or stat.S_ISLNK(info.external_attr >> 16)
                ):
                    return ZipInspection(
                        is_valid_zip=True,
                        is_vqa_package=False,
                        reason=f"ZIP 含不安全路径或符号链接: {info.filename}",
                        member_count=len(infos),
                    )
                total_size += info.file_size
                if not info.is_dir():
                    file_paths[p] = info

            if total_size > MAX_UNCOMPRESSED_BYTES:
                return ZipInspection(
                    is_valid_zip=True,
                    is_vqa_package=False,
                    reason="ZIP 解压后体积超过 20 GiB 限制",
                    member_count=len(infos),
                    uncompressed_bytes=total_size,
                )

            bilingual_paths = [
                p for p in file_paths if p.name == "questions.bilingual.json" and "__MACOSX" not in p.parts
            ]
            if len(bilingual_paths) != 1:
                return ZipInspection(
                    is_valid_zip=True,
                    is_vqa_package=False,
                    reason=(
                        f"需要恰好 1 份 questions.bilingual.json，当前找到 {len(bilingual_paths)} 份"
                    ),
                    member_count=len(infos),
                    uncompressed_bytes=total_size,
                )

            card_path = bilingual_paths[0]
            review_dir = card_path.parent
            required = ("video.mp4", "questions.json", "audit.production.json")
            missing = [name for name in required if (review_dir / name) not in file_paths]
            if missing:
                return ZipInspection(
                    is_valid_zip=True,
                    is_vqa_package=False,
                    reason=f"同层缺少必需文件: {', '.join(missing)}",
                    member_count=len(infos),
                    uncompressed_bytes=total_size,
                )

            try:
                card_raw = zf.read(file_paths[card_path]).decode("utf-8-sig")
                card = json.loads(card_raw)
                video_id = str(card.get("video_id") or "").strip()
            except Exception as exc:
                return ZipInspection(
                    is_valid_zip=True,
                    is_vqa_package=False,
                    reason=f"questions.bilingual.json 解析失败: {exc}",
                    member_count=len(infos),
                    uncompressed_bytes=total_size,
                )

            if not video_id or not SAFE_VIDEO_ID_RE.match(video_id):
                return ZipInspection(
                    is_valid_zip=True,
                    is_vqa_package=False,
                    reason=f"video_id 非法或为空: {video_id!r}",
                    member_count=len(infos),
                    uncompressed_bytes=total_size,
                )

            qc_reports = [
                p for p in file_paths if p.name == "qc-report.md" and "__MACOSX" not in p.parts
            ]

            return ZipInspection(
                is_valid_zip=True,
                is_vqa_package=True,
                video_id=video_id,
                has_qc_report=len(qc_reports) == 1,
                reason="ok",
                member_count=len(infos),
                uncompressed_bytes=total_size,
            )
    except zipfile.BadZipFile:
        return ZipInspection(
            is_valid_zip=False,
            is_vqa_package=False,
            reason="ZIP 文件损坏或格式无效",
        )
    except Exception as exc:
        return ZipInspection(
            is_valid_zip=False,
            is_vqa_package=False,
            reason=f"读取 ZIP 失败: {exc}",
        )


def find_existing_job_by_sha256(jobs_dir: Path, sha256: str) -> dict | None:
    if not sha256 or not jobs_dir.is_dir():
        return None
    for job_file in sorted(jobs_dir.glob("*/job.json"), reverse=True):
        try:
            data = json.loads(job_file.read_text(encoding="utf-8"))
        except Exception:
            continue
        if data.get("input_sha256") == sha256:
            return data
    return None


def find_existing_file_by_sha256(directory: Path, sha256: str, size_bytes: int) -> Path | None:
    if not directory.is_dir():
        return None
    for candidate in sorted(directory.iterdir()):
        if not candidate.is_file() or candidate.name.startswith("."):
            continue
        try:
            if candidate.stat().st_size != size_bytes:
                continue
            if sha256_file(candidate) == sha256:
                return candidate
        except OSError:
            continue
    return None


def resolve_target_path(
    target_dir: Path,
    safe_name: str,
    sha256: str,
    size_bytes: int,
) -> tuple[Path, bool]:
    """Return (destination_path, already_present_with_same_hash).

    - Reuses an existing file with identical SHA-256 (even if renamed).
    - Never overwrites a different file with the same filename; appends timestamp + short hash.
    """
    target_dir.mkdir(parents=True, exist_ok=True)
    exact = find_existing_file_by_sha256(target_dir, sha256, size_bytes)
    if exact is not None:
        return exact, True

    candidate = target_dir / safe_name
    if not candidate.exists():
        return candidate, False

    stem = candidate.stem
    suffix = candidate.suffix
    stamp = dt.datetime.now(CN_TZ).strftime("%Y%m%d_%H%M%S")
    return target_dir / f"{stem}__{stamp}_{sha256[:8]}{suffix}", False


def format_size(num_bytes: int) -> str:
    value = float(max(0, num_bytes))
    for unit in ("B", "KiB", "MiB", "GiB"):
        if value < 1024.0 or unit == "GiB":
            return f"{value:.1f} {unit}" if unit != "B" else f"{int(value)} B"
        value /= 1024.0
    return f"{num_bytes} B"


def redact_secrets(text: str, secrets: Iterable[str]) -> str:
    redacted = text
    for secret in secrets:
        if secret:
            redacted = redacted.replace(secret, "[REDACTED]")
    return redacted
