#!/usr/bin/env python3
"""VQA Workflow Visual Dashboard & ZIP Upload Server (stdlib only).

Listens on 0.0.0.0:34832 by default.
Read-only live monitoring of:
  - VideoQA_Validation_Workflow/inbox/
  - VideoQA_Validation_Workflow/jobs/
  - VideoQA_Validation_Workflow/results/
  - delivery_runs/ (pi 1.6.12 prepare / visual-language / item audit / reports)
  - deliveries/ & delivery_receipts/
  - Google Drive `gdrive:VQA交付` via rclone lsjson (cached asynchronously)
Plus safe chunked ZIP upload directly into VideoQA_Validation_Workflow/inbox/.
"""
from __future__ import annotations

import argparse
from collections import Counter
from datetime import datetime
from http import cookies
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import mimetypes
import os
from pathlib import Path
import re
import secrets
import shutil
import socket
import sqlite3
import subprocess
import sys
import threading
import time
from urllib.parse import parse_qs, quote, unquote, urlsplit
import zipfile

try:
    from dashboard.remote_api import (
        ApiError,
        KNOWN_EVAL_MODELS,
        KNOWN_EVAL_MODEL_IDS,
        MAX_CHUNK_BYTES,
        MAX_UPLOAD_BYTES,
        RemoteApiService,
        atomic_write_json,
        build_workflow_cli_preview,
        compute_skipped_eval_models,
        format_gemini_fps_arg,
        normalize_gemini_fps,
        parse_chunk_offset,
    )
    from dashboard.general_uploads import GeneralFileUploadStore
    from dashboard.delivery_review import (
        find_delivery_zip,
        inspect_delivery_summary,
        load_delivery_review,
        load_trajectory_detail,
        package_delivery_zip,
        update_delivery_scores,
        upload_delivery_to_gdrive,
    )
    from dashboard.pi_delivery_upload import PiDeliveryUploadStore
    from dashboard.question_editor import QuestionEditorService
    from dashboard.trash_manager import trash_general_file, trash_video_package
except ImportError:
    from remote_api import (  # type: ignore[no-redef]
        ApiError,
        KNOWN_EVAL_MODELS,
        KNOWN_EVAL_MODEL_IDS,
        MAX_CHUNK_BYTES,
        MAX_UPLOAD_BYTES,
        RemoteApiService,
        atomic_write_json,
        build_workflow_cli_preview,
        compute_skipped_eval_models,
        format_gemini_fps_arg,
        normalize_gemini_fps,
        parse_chunk_offset,
    )
    from general_uploads import GeneralFileUploadStore  # type: ignore[no-redef]
    from delivery_review import (  # type: ignore[no-redef]
        find_delivery_zip,
        inspect_delivery_summary,
        load_delivery_review,
        load_trajectory_detail,
        package_delivery_zip,
        update_delivery_scores,
        upload_delivery_to_gdrive,
    )
    from pi_delivery_upload import PiDeliveryUploadStore  # type: ignore[no-redef]
    from question_editor import QuestionEditorService  # type: ignore[no-redef]
    from trash_manager import trash_general_file, trash_video_package  # type: ignore[no-redef]

PROJECT_ROOT = Path(os.environ.get("VQA_WORKFLOW_ROOT") or Path(__file__).resolve().parent.parent).resolve()
DASHBOARD_DIR = Path(__file__).resolve().parent
WORKFLOW_DIR = PROJECT_ROOT / "VideoQA_Validation_Workflow"
INBOX_DIR = WORKFLOW_DIR / "inbox"
JOBS_DIR = WORKFLOW_DIR / "jobs"
RESULTS_DIR = WORKFLOW_DIR / "results"
READY_DIR = WORKFLOW_DIR / "ready"
DELIVERY_RUNS_DIR = PROJECT_ROOT / "delivery_runs"
DELIVERIES_DIR = PROJECT_ROOT / "deliveries"
RECEIPTS_DIR = PROJECT_ROOT / "delivery_receipts"
GENERAL_UPLOADS_DIR = PROJECT_ROOT / "general_uploads"
TOKEN_FILE = PROJECT_ROOT / ".vqa_inbox_upload_token"
UPLOAD_TMP_DIR = INBOX_DIR / ".dashboard_upload_tmp"

RCLONE_BIN = shutil.which("rclone") or str(Path.home() / ".local/bin/rclone")
GDRIVE_REMOTE = os.environ.get("GDRIVE_REMOTE", "gdrive")
GDRIVE_DIR = os.environ.get("GDRIVE_DIR", "VQA交付")
DEFAULT_FOLDER_LINK = os.environ.get("GDRIVE_FOLDER_LINK", "")

VIDEO_ID_RE = re.compile(r"(?:^|[_\-\s])(\d{2,5})(?:$|[_\-\.])")
REVIEWER_NUM_RE = re.compile(r"^reviewer_[^_]+_(\d{2,5})$")
B163_VID_RE = re.compile(r"(?:^|[_\-\s])(b163_\d+)(?:$|[_\-\.])", re.I)
NAMED_VID_RE = re.compile(r"(?:^|[_\-\s])((?:daily|science)-\d+)(?:$|[_\-\.])", re.I)
JOB_ID_IN_NAME_RE = re.compile(r"(20\d{6}_\d{6}_\d{6}_[0-9a-f]{8})")
RUN_VID_RE = re.compile(r"^(\d{2,5})(?:_r(\d+))?")
RUN_SUFFIX_RE = re.compile(r"^(.+?)_(?:r(\d+)|v(\d+))$")
SAFE_FILENAME_RE = re.compile(r'[<>:"/\\|?*\x00-\x1f]')
PI_RECHECK_STATE_FILE = DASHBOARD_DIR / "pi_recheck_state.json"

_ZIP_META_CACHE_LOCK = threading.Lock()
_ZIP_META_CACHE: dict[tuple[str, float, int], dict] = {}
_GEMINI_JOB_CACHE_LOCK = threading.Lock()
_GEMINI_JOB_CACHE: dict[str, dict] = {}
_GEMINI_RESULT_CACHE_LOCK = threading.Lock()
_GEMINI_RESULT_CACHE: dict[tuple[str, int, int], dict | None] = {}
_PI_RUN_CACHE_LOCK = threading.Lock()
_PI_RUN_CACHE: dict[str, tuple[tuple, tuple[str, dict] | None]] = {}


def _stat_sig(path: Path | None) -> tuple[int, int] | None:
    if path is None:
        return None
    try:
        st = path.stat()
        return (st.st_mtime_ns, st.st_size)
    except OSError:
        return None


def load_auth_token() -> str:
    env_tok = os.environ.get("VQA_DASHBOARD_TOKEN", "").strip()
    if env_tok:
        return env_tok
    if TOKEN_FILE.is_file():
        return TOKEN_FILE.read_text(encoding="utf-8").strip()
    return ""


def read_json_safe(path: Path) -> dict | list | None:
    try:
        return json.loads(path.read_text(encoding="utf-8-sig"))
    except Exception:
        return None


def fmt_mtime(ts: float | None) -> str:
    if not ts:
        return ""
    return datetime.fromtimestamp(ts).strftime("%Y-%m-%d %H:%M:%S")


def read_zip_card_meta_cached(zpath: Path) -> dict:
    """Cached lookup of (video_id, video_title, video_category) from questions.json inside a ZIP."""
    try:
        st = zpath.stat()
    except OSError:
        return {}
    key = (str(zpath.resolve()), st.st_mtime, st.st_size)
    with _ZIP_META_CACHE_LOCK:
        hit = _ZIP_META_CACHE.get(key)
        if hit is not None:
            return hit

    meta: dict = {}
    try:
        with zipfile.ZipFile(zpath, "r") as zf:
            cands = [
                n for n in zf.namelist()
                if not n.endswith("/") and (n == "questions.json" or n.endswith("/questions.json"))
            ]
            if cands:
                qm = sorted(cands, key=len)[0]
                qdoc = json.loads(zf.read(qm).decode("utf-8-sig"))
                if isinstance(qdoc, dict):
                    meta = {
                        "video_id": str(qdoc.get("video_id") or "").strip(),
                        "video_title": str(qdoc.get("video_title") or "").strip(),
                        "video_category": str(qdoc.get("video_category") or "").strip(),
                    }
    except Exception:
        meta = {}

    with _ZIP_META_CACHE_LOCK:
        if len(_ZIP_META_CACHE) > 2048:
            _ZIP_META_CACHE.clear()
        _ZIP_META_CACHE[key] = meta
    return meta


def load_task_video_id_map(remote_api: RemoteApiService | None = None) -> dict[str, str]:
    """Load filename -> canonical video_id mapping from remote_jobs.db tasks table."""
    db_path = getattr(remote_api, "db_path", None) or (DASHBOARD_DIR / "remote_jobs.db")
    db_path = Path(db_path)
    if not db_path.is_file():
        return {}
    mapping: dict[str, str] = {}
    try:
        conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=2.0)
        try:
            rows = conn.execute(
                "SELECT saved_filename, original_filename, video_id FROM tasks WHERE video_id IS NOT NULL AND video_id != '' AND status != 'deleted' ORDER BY id ASC"
            ).fetchall()
            for saved_fn, orig_fn, vid in rows:
                v = str(vid).strip()
                if not v:
                    continue
                if orig_fn:
                    mapping[str(orig_fn).strip()] = v
                if saved_fn:
                    mapping[str(saved_fn).strip()] = v
        finally:
            conn.close()
    except Exception:
        return {}
    return mapping


def extract_video_id(name: str) -> str | None:
    stem = Path(name).stem
    # 1) Classic reviewer_<cat>_156.zip
    m = REVIEWER_NUM_RE.match(stem)
    if m:
        return m.group(1)
    # 2) b163_082 style
    m = B163_VID_RE.search(stem)
    if m:
        return m.group(1).lower()
    # 3) daily-027 / science-078 style
    m = NAMED_VID_RE.search(stem)
    if m:
        return m.group(1).lower()
    # 4) Leading numeric id e.g. 156_20261129_...
    m = re.match(r"^(\d{2,5})_", stem)
    if m:
        return m.group(1)
    # 5) Trailing numeric id, skipping MMDD delivery date suffixes on English titles like "Daily Life_..._1130"
    m = re.search(r"_(\d{2,5})$", stem)
    if m:
        num = m.group(1)
        if " " in stem and re.fullmatch(r"(?:0[1-9]|1[0-2])(?:0[1-9]|[12]\d|3[01])", num):
            return None
        return num
    # 6) Fallback generic numeric match (skip hardened_colleague_17_ prefix collisions)
    cleaned = re.sub(r"^hardened_colleague_\d+_", "", stem)
    m = VIDEO_ID_RE.search(cleaned)
    return m.group(1) if m else None


def resolve_inbox_video_id(zpath: Path, task_vid_map: dict[str, str]) -> tuple[str, dict]:
    """4-tier canonical video_id resolver for inbox ZIPs (eliminates filename collisions)."""
    fname = zpath.name
    meta = read_zip_card_meta_cached(zpath)
    # Tier 1: remote_jobs.db tasks table (exact authoritative video_id)
    if fname in task_vid_map:
        return task_vid_map[fname], meta
    # Tier 2: classic reviewer_<cat>_<num>.zip (preserves legacy 156..167 IDs even if inner card differs)
    m_cls = REVIEWER_NUM_RE.match(zpath.stem)
    if m_cls:
        return m_cls.group(1), meta
    # Tier 3: inner questions.json video_id
    if meta.get("video_id"):
        return meta["video_id"], meta
    # Tier 4: enhanced filename regex or full stem fallback (never collides silently)
    return extract_video_id(fname) or zpath.stem, meta


def extract_category_from_filename(name: str) -> str:
    stem = Path(name).stem
    m = re.match(r"^reviewer_([^_]+?)_", stem)
    return m.group(1) if m else ""


class DriveCache:
    """Thread-safe async cache of `gdrive:VQA交付` contents via rclone."""

    def __init__(self, refresh_interval: int = 90) -> None:
        self.refresh_interval = refresh_interval
        self._lock = threading.RLock()
        self._refreshing = False
        self._data: dict = {
            "remote": f"{GDRIVE_REMOTE}:{GDRIVE_DIR}",
            "folder_name": GDRIVE_DIR,
            "folder_link": DEFAULT_FOLDER_LINK,
            "files": [],
            "updated_at": None,
            "status": "loading",
            "error": None,
        }
        self._last_ts = 0.0

    def snapshot(self) -> dict:
        with self._lock:
            now = time.time()
            should_trigger = (not self._refreshing) and (now - self._last_ts > self.refresh_interval)
            snap = json.loads(json.dumps(self._data, ensure_ascii=False))
        if should_trigger:
            self.trigger_refresh()
        return snap

    def trigger_refresh(self, wait: bool = False) -> dict:
        with self._lock:
            if self._refreshing and not wait:
                return json.loads(json.dumps(self._data, ensure_ascii=False))
            self._refreshing = True

        if wait:
            self._do_refresh()
            with self._lock:
                return json.loads(json.dumps(self._data, ensure_ascii=False))

        t = threading.Thread(target=self._do_refresh, name="drive-cache-refresh", daemon=True)
        t.start()
        with self._lock:
            return json.loads(json.dumps(self._data, ensure_ascii=False))

    def _do_refresh(self) -> None:
        remote_path = f"{GDRIVE_REMOTE}:{GDRIVE_DIR}"
        try:
            if not Path(RCLONE_BIN).is_file():
                raise RuntimeError(f"rclone not found at {RCLONE_BIN}")
            res = subprocess.run(
                [RCLONE_BIN, "lsjson", remote_path],
                capture_output=True,
                text=True,
                timeout=35,
            )
            if res.returncode != 0:
                err = (res.stderr or res.stdout or "").strip().splitlines()[-1:]
                raise RuntimeError("; ".join(err) or f"rclone exit {res.returncode}")
            raw_items = json.loads(res.stdout or "[]")
            files = []
            for item in raw_items:
                if item.get("IsDir"):
                    continue
                fid = item.get("ID", "")
                name = item.get("Name", "")
                files.append({
                    "name": name,
                    "size": int(item.get("Size") or 0),
                    "mod_time": item.get("ModTime", ""),
                    "id": fid,
                    "link": f"https://drive.google.com/file/d/{fid}/view" if fid else "",
                    "download_link": f"https://drive.google.com/uc?id={fid}&export=download" if fid else "",
                    "video_id": extract_video_id(name),
                })
            files.sort(key=lambda x: x.get("mod_time", ""), reverse=True)

            # Resolve folder link once if not set
            folder_link = self._data.get("folder_link") or DEFAULT_FOLDER_LINK
            if not folder_link:
                lk = subprocess.run(
                    [RCLONE_BIN, "link", remote_path],
                    capture_output=True,
                    text=True,
                    timeout=25,
                )
                if lk.returncode == 0 and lk.stdout.strip():
                    folder_link = lk.stdout.strip().splitlines()[-1].strip()

            with self._lock:
                self._data = {
                    "remote": remote_path,
                    "folder_name": GDRIVE_DIR,
                    "folder_link": folder_link,
                    "files": files,
                    "updated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                    "status": "ok",
                    "error": None,
                }
                self._last_ts = time.time()
        except Exception as exc:
            with self._lock:
                self._data["status"] = "error"
                self._data["error"] = str(exc)
                self._last_ts = time.time() - (self.refresh_interval - 20)
        finally:
            with self._lock:
                self._refreshing = False


DRIVE_CACHE = DriveCache(refresh_interval=90)


def get_running_processes() -> dict:
    """Detect active workflow.py and feishu_bridge processes."""
    active_workflows: list[dict] = []
    feishu_alive = False
    try:
        out = subprocess.check_output(["ps", "-eo", "pid,etime,args"], text=True, timeout=5)
        for line in out.splitlines()[1:]:
            if "feishu_bridge.bot" in line and "grep" not in line:
                feishu_alive = True
            if "workflow.py" in line and "grep" not in line:
                parts = line.strip().split(None, 2)
                if len(parts) == 3:
                    pid, etime, cmd = parts
                    active_workflows.append({"pid": int(pid), "etime": etime, "cmd": cmd})
    except Exception:
        pass
    return {
        "workflow_count": len(active_workflows),
        "workflows": active_workflows,
        "feishu_bridge_alive": feishu_alive,
    }


def load_decisions_for_run(work_dir: Path) -> tuple[list[dict], bool]:
    """Load finalized decisions.jsonl or live partial decisions_*.jsonl from subagents."""
    main_file = work_dir / "decisions.jsonl"
    items: list[dict] = []
    is_finalized_file = False

    def parse_jsonl(path: Path) -> list[dict]:
        rows = []
        if not path.is_file():
            return rows
        for raw in path.read_text(encoding="utf-8-sig", errors="replace").splitlines():
            line = raw.strip()
            if not line:
                continue
            try:
                rows.append(json.loads(line))
            except Exception:
                continue
        return rows

    main_rows = parse_jsonl(main_file)
    if main_rows:
        return main_rows, True

    # Fallback: merge live partial subagent outputs (decisions_A.jsonl, etc.)
    by_key: dict[str, dict] = {}
    for p in sorted(work_dir.glob("decisions_*.jsonl")):
        for row in parse_jsonl(p):
            k = row.get("key")
            if k:
                by_key[k] = row
    return list(by_key.values()), False


def parse_run_dir_identity(rdir: Path) -> tuple[str | None, int]:
    """Parse (video_id, round_num) from a delivery_runs/<name> directory."""
    name = rdir.name
    m_num = RUN_VID_RE.match(name)
    if m_num:
        # Handle 156_r2, 156_v63, 165, 166_r2_repaired
        vid = m_num.group(1)
        round_num = int(m_num.group(2)) if m_num.group(2) else 1
        return vid, round_num
    m_suf = RUN_SUFFIX_RE.match(name)
    if m_suf:
        vid = m_suf.group(1)
        round_num = int(m_suf.group(2)) if m_suf.group(2) else 1
        return vid, round_num
    # Fallback: read queue.jsonl or questions.json inside run dir
    qfile = rdir / "work" / "queue.jsonl"
    if qfile.is_file():
        first = qfile.read_text(encoding="utf-8", errors="replace").splitlines()[:1]
        if first:
            try:
                qvid = str(json.loads(first[0]).get("context", {}).get("video_id") or "").strip()
                if qvid:
                    return qvid, 1
            except Exception:
                pass
    qjson = rdir / "questions.json"
    if qjson.is_file():
        qdoc = read_json_safe(qjson)
        if isinstance(qdoc, dict) and qdoc.get("video_id"):
            return str(qdoc["video_id"]).strip(), 1
    return None, 1


def scan_pi_runs() -> dict[str, list[dict]]:
    """Scan delivery_runs/* and group runs by video_id (cached per run-dir file mtimes)."""
    grouped: dict[str, list[dict]] = {}
    if not DELIVERY_RUNS_DIR.is_dir():
        return grouped

    for rdir in sorted(DELIVERY_RUNS_DIR.iterdir()):
        if not rdir.is_dir():
            continue
        work = rdir / "work"
        reports = rdir / "reports"
        work_is_dir = work.is_dir()
        reports_is_dir = reports.is_dir()
        if not work_is_dir and not reports_is_dir:
            continue

        rdir_key = str(rdir.resolve())
        dec_parts = sorted(work.glob("decisions_*.jsonl")) if work_is_dir else []
        lang_parts = sorted(work.glob("lang_part_*.json")) if work_is_dir else []
        sig = (
            _stat_sig(rdir),
            _stat_sig(work / "inventory.json") if work_is_dir else None,
            _stat_sig(work / "queue.jsonl") if work_is_dir else None,
            _stat_sig(work / "language-review.json") if work_is_dir else None,
            _stat_sig(work / "decisions.jsonl") if work_is_dir else None,
            tuple((p.name, _stat_sig(p)) for p in dec_parts),
            tuple((p.name, _stat_sig(p)) for p in lang_parts),
            _stat_sig(reports / "qc-result.json") if reports_is_dir else None,
            _stat_sig(reports / "qc-report.md") if reports_is_dir else None,
            _stat_sig(rdir / "questions.json"),
        )
        with _PI_RUN_CACHE_LOCK:
            cached = _PI_RUN_CACHE.get(rdir_key)
        if cached is not None and cached[0] == sig:
            hit = cached[1]
            if hit is not None:
                c_vid, c_entry = hit
                grouped.setdefault(c_vid, []).append(dict(c_entry))
            continue

        vid, round_num = parse_run_dir_identity(rdir)
        inv = read_json_safe(work / "inventory.json") or {}
        if not vid:
            with _PI_RUN_CACHE_LOCK:
                if len(_PI_RUN_CACHE) > 2048:
                    _PI_RUN_CACHE.clear()
                _PI_RUN_CACHE[rdir_key] = (sig, None)
            continue

        # Queue / metadata
        queue_items: list[dict] = []
        qfile = work / "queue.jsonl"
        if qfile.is_file():
            for line in qfile.read_text(encoding="utf-8", errors="replace").splitlines():
                if line.strip():
                    try:
                        queue_items.append(json.loads(line))
                    except Exception:
                        pass

        meta_ctx = queue_items[0].get("context", {}) if queue_items else {}
        submission = inv.get("submission", {}) if isinstance(inv, dict) else {}

        # Visual language review
        lang_rev = read_json_safe(work / "language-review.json")
        lang_info = None
        if isinstance(lang_rev, dict) and isinstance(lang_rev.get("windows"), list):
            en_words = 0
            other_words = 0
            for w in lang_rev["windows"]:
                for e in w.get("entries", []):
                    en_words += int(e.get("english_words") or 0)
                    other_words += int(e.get("other_words") or 0)
            total_w = en_words + other_words
            other_pct = round(other_words / total_w * 100, 2) if total_w > 0 else 0.0
            lang_info = {
                "windows_reviewed": len(lang_rev["windows"]),
                "english_words": en_words,
                "other_words": other_words,
                "other_pct": other_pct,
                "passed": other_pct <= 15.0,
            }
        elif lang_parts:
            lang_info = {"in_progress": True, "parts_done": len(lang_parts)}

        # Decisions (final or live partial)
        decisions, decisions_merged = load_decisions_for_run(work)
        dec_counts = Counter(d.get("status", "unknown") for d in decisions)
        total_items = int((inv.get("coverage") or {}).get("total") or len(queue_items) or 0)

        # Final reports
        qc_result = read_json_safe(reports / "qc-result.json")
        qc_report_exists = (reports / "qc-report.md").is_file()

        # Determine pi stage
        if isinstance(qc_result, dict):
            outcome = qc_result.get("outcome")
            auto_qc = qc_result.get("autoQcResult")
            if outcome == "passed" and auto_qc == "aproved":
                pi_state = "passed"
                pi_label = "pi 质检通过"
            elif outcome == "not_passed":
                pi_state = "rejected"
                pi_label = "pi 打回（待修复）"
            else:
                pi_state = "failed"
                pi_label = f"pi 异常 ({outcome})"
        elif decisions:
            if len(decisions) >= total_items and total_items > 0:
                rejected_n = sum(v for k, v in dec_counts.items() if k != "correct")
                if rejected_n > 0:
                    pi_state = "auditing_reject"
                    pi_label = f"逐题审完（发现 {rejected_n} 处需修）"
                else:
                    pi_state = "auditing"
                    pi_label = "逐题审完，待汇总报告"
            else:
                pi_state = "auditing"
                pi_label = f"逐题核验中 ({len(decisions)}/{total_items})"
        elif lang_info and not lang_info.get("in_progress"):
            pi_state = "auditing"
            pi_label = f"画面通过，逐题核验中 (0/{total_items})"
        elif lang_info and lang_info.get("in_progress"):
            pi_state = "language"
            pi_label = f"画面文字检查中 ({lang_info['parts_done']}/4段)"
        elif submission.get("status") == "passed":
            pi_state = "prepared"
            pi_label = "格式通过，待查画面"
        else:
            pi_state = "preparing"
            pi_label = "准备中"

        run_entry = {
            "run_id": rdir.name,
            "round_num": round_num,
            "mtime": rdir.stat().st_mtime,
            "video_title": meta_ctx.get("video_title", ""),
            "video_category": meta_ctx.get("video_category", ""),
            "video_subcategory": meta_ctx.get("video_subcategory", ""),
            "duration_sec": submission.get("duration_sec") or meta_ctx.get("duration_sec"),
            "inner_sha256": submission.get("sha256", ""),
            "format_passed": submission.get("status") == "passed",
            "total_items": total_items,
            "reviewed_items": len(decisions),
            "decisions_merged": decisions_merged,
            "decision_counts": dict(dec_counts),
            "language": lang_info,
            "qc_result": qc_result,
            "has_qc_report": qc_report_exists,
            "pi_state": pi_state,
            "pi_label": pi_label,
        }
        with _PI_RUN_CACHE_LOCK:
            if len(_PI_RUN_CACHE) > 2048:
                _PI_RUN_CACHE.clear()
            _PI_RUN_CACHE[rdir_key] = (sig, (vid, run_entry))
        grouped.setdefault(vid, []).append(dict(run_entry))

    for vid in grouped:
        grouped[vid].sort(key=lambda x: (x["round_num"], x["mtime"]), reverse=True)
    return grouped


def _parse_single_gemini_job_cached(jdir: Path) -> dict | None:
    """Parse one jobs/2026* directory with per-file (mtime_ns, size) caching.

    Avoids re-parsing multi-MB records.json files for unchanged/completed jobs.
    """
    jdir_key = str(jdir.resolve())
    job_path = jdir / "job.json"
    sig_job = _stat_sig(job_path)
    if sig_job is None:
        return None
    jdir_sig = _stat_sig(jdir)
    results_root = jdir / "run/results"
    results_root_sig = _stat_sig(results_root)

    with _GEMINI_JOB_CACHE_LOCK:
        cached = _GEMINI_JOB_CACHE.get(jdir_key)
    if cached is not None:
        plan_path: Path | None = cached["plan_path"]
        qjson_path: Path | None = cached["qjson_path"]
        if (
            cached["sig_job"] == sig_job
            and cached["jdir_sig"] == jdir_sig
            and cached["results_root_sig"] == results_root_sig
            and (
                (plan_path is None)
                or (
                    _stat_sig(plan_path) == cached["sig_plan"]
                    and _stat_sig(cached["summary_path"]) == cached["sig_summary"]
                    and _stat_sig(cached["records_path"]) == cached["sig_records"]
                )
            )
            and (
                (qjson_path is not None and _stat_sig(qjson_path) == cached["sig_qjson"])
                or (qjson_path is None and _stat_sig(jdir / "received/review/questions.json") is None)
            )
        ):
            return cached["parsed"]

    j = read_json_safe(job_path)
    if not isinstance(j, dict):
        return None
    fname = j.get("input_filename", "")

    # Locate plan/records/summary (respect versioned run_directory if present)
    run_dir_name = str(j.get("run_directory") or "run")
    active_results_root = jdir / run_dir_name / "results"
    plans = list(active_results_root.glob("*/plan.json")) if active_results_root.is_dir() else (
        list(results_root.glob("*/plan.json")) if results_root.is_dir() else []
    )
    models_summary: dict[str, list[dict]] = {}
    total_calls = 0
    ok_calls = 0
    running_calls = 0
    error_calls = 0
    try:
        last_activity = jdir.stat().st_mtime
    except OSError:
        last_activity = 0.0

    plan_path = plans[0] if plans else None
    summary_path: Path | None = None
    records_path: Path | None = None
    sig_plan = None
    sig_summary = None
    sig_records = None

    if plan_path is not None:
        pdir = plan_path.parent
        summary_path = pdir / "summary.json"
        records_path = pdir / "records.json"
        sig_plan = _stat_sig(plan_path)
        sig_summary = _stat_sig(summary_path)
        sig_records = _stat_sig(records_path)
        plan = read_json_safe(plan_path) or {}
        summary = read_json_safe(summary_path) or {}
        recs = read_json_safe(records_path) or {}
        if records_path.is_file():
            try:
                last_activity = max(last_activity, records_path.stat().st_mtime)
            except OSError:
                pass

        exec_models = set(
            j.get("execution_models")
            or (plan.get("config") or {}).get("active_models")
            or plan.get("models")
            or ["claude-opus-5-5"]
        )
        for m in summary.get("models", []):
            mname = m.get("model")
            if mname not in exec_models:
                continue
            m_rounds = []
            for r in m.get("rounds", []):
                rno = r.get("round")
                insts = [i for u in r.get("units", []) for i in u.get("instances", [])]
                if rno > 2:
                    # Only include R3+ if actually started
                    if not any(i["call_id"] in recs for i in insts):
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
                done_cnt = c["ok:correct"] + c["ok:incorrect"] + c["ok:ungraded"]
                scored_cnt = c["ok:correct"] + c["ok:incorrect"]
                acc_pct = round(c["ok:correct"] / scored_cnt * 100.0, 1) if scored_cnt > 0 else None
                m_rounds.append({
                    "round": rno,
                    "total": len(insts),
                    "correct": c["ok:correct"],
                    "incorrect": c["ok:incorrect"],
                    "ungraded": c["ok:ungraded"],
                    "running": c["running"],
                    "error": c["error"],
                    "pending": c["pending"],
                    "done": done_cnt,
                    "scored": scored_cnt,
                    "accuracy_pct": acc_pct,
                    "auto_outcome": r.get("auto_outcome"),
                })
            models_summary[mname] = m_rounds

    # Read title/category/video_id from received questions.json if available
    title = ""
    category = extract_category_from_filename(fname)
    card_vid = ""
    qjson_path = None
    sig_qjson = None
    review_rel = j.get("review_folder")
    q_cands = ([jdir / review_rel / "questions.json"] if review_rel else []) + [jdir / "received/review/questions.json"]
    for qjson in q_cands:
        if qjson.is_file():
            qjson_path = qjson
            sig_qjson = _stat_sig(qjson)
            qdoc = read_json_safe(qjson)
            if isinstance(qdoc, dict):
                title = qdoc.get("video_title", "")
                if qdoc.get("video_category"):
                    category = qdoc["video_category"]
                if qdoc.get("video_id"):
                    card_vid = str(qdoc["video_id"])
            break

    outcome_vid = str((j.get("result_outcome") or {}).get("video_id") or "")
    invoked_models = list(
        j.get("invoked_models")
        or j.get("execution_models")
        or list(models_summary.keys())
    )
    skipped_models = (
        list(j["skipped_models"])
        if isinstance(j.get("skipped_models"), list)
        else compute_skipped_eval_models(invoked_models)
    )
    target_rounds = int(
        j.get("target_rounds")
        or (j.get("result_outcome") or {}).get("target_rounds")
        or 2
    )
    cli_command = str(j.get("cli_command") or "") or (
        build_workflow_cli_preview("start", fname or jdir.name, invoked_models, target_rounds)
        if invoked_models
        else ""
    )
    run_dir_name = str(j.get("run_directory") or "run")
    has_run_json = (jdir / run_dir_name / "run.json").is_file()
    parsed = {
        "job_id": jdir.name,
        "input_filename": fname,
        "state": j.get("state"),
        "outcome": j.get("result_outcome") or j.get("outcome"),
        "error": j.get("error"),
        "run_directory": run_dir_name,
        "has_plan": plan_path is not None and has_run_json,
        "execution_models": j.get("execution_models") or invoked_models,
        "invoked_models": invoked_models,
        "skipped_models": skipped_models,
        "target_rounds": target_rounds,
        "gemini_fps": j.get("gemini_fps"),
        "cli_command": cli_command,
        "models": models_summary,
        "total_calls": total_calls,
        "ok_calls": ok_calls,
        "running_calls": running_calls,
        "error_calls": error_calls,
        "last_activity": fmt_mtime(last_activity),
        "last_activity_ts": last_activity,
        "video_title": title,
        "video_category": category,
        "card_vid": card_vid,
        "outcome_vid": outcome_vid,
    }
    with _GEMINI_JOB_CACHE_LOCK:
        if len(_GEMINI_JOB_CACHE) > 2048:
            _GEMINI_JOB_CACHE.clear()
        _GEMINI_JOB_CACHE[jdir_key] = {
            "sig_job": sig_job,
            "jdir_sig": jdir_sig,
            "results_root_sig": results_root_sig,
            "plan_path": plan_path,
            "summary_path": summary_path,
            "records_path": records_path,
            "sig_plan": sig_plan,
            "sig_summary": sig_summary,
            "sig_records": sig_records,
            "qjson_path": qjson_path,
            "sig_qjson": sig_qjson,
            "parsed": parsed,
        }
    return parsed


def scan_gemini_jobs(task_vid_map: dict[str, str] | None = None) -> tuple[dict[str, dict], dict[str, str]]:
    """Scan VideoQA_Validation_Workflow/jobs/2026* keyed by canonical video_id.

    Returns (jobs_by_vid, job_id_to_vid).
    """
    by_vid: dict[str, dict] = {}
    job_id_to_vid: dict[str, str] = {}
    if not JOBS_DIR.is_dir():
        return by_vid, job_id_to_vid
    tmap = task_vid_map or {}

    for jdir in sorted(JOBS_DIR.glob("2026*")):
        if not jdir.is_dir():
            continue
        parsed = _parse_single_gemini_job_cached(jdir)
        if parsed is None:
            continue
        fname = parsed["input_filename"]
        vid = extract_video_id(fname) or jdir.name
        if fname and fname in tmap:
            vid = tmap[fname]
        elif fname and REVIEWER_NUM_RE.match(Path(fname).stem):
            vid = REVIEWER_NUM_RE.match(Path(fname).stem).group(1)  # type: ignore[union-attr]
        elif parsed["outcome_vid"] or parsed["card_vid"]:
            vid = parsed["outcome_vid"] or parsed["card_vid"]

        job_id_to_vid[jdir.name] = vid
        entry = {
            "job_id": parsed["job_id"],
            "video_id": vid,
            "input_filename": fname,
            "state": parsed["state"],
            "outcome": parsed["outcome"],
            "error": parsed["error"],
            "run_directory": parsed["run_directory"],
            "has_plan": parsed["has_plan"],
            "execution_models": parsed["execution_models"],
            "invoked_models": parsed["invoked_models"],
            "skipped_models": parsed["skipped_models"],
            "target_rounds": parsed["target_rounds"],
            "gemini_fps": parsed["gemini_fps"],
            "cli_command": parsed["cli_command"],
            "models": parsed["models"],
            "total_calls": parsed["total_calls"],
            "ok_calls": parsed["ok_calls"],
            "running_calls": parsed["running_calls"],
            "error_calls": parsed["error_calls"],
            "last_activity": parsed["last_activity"],
            "last_activity_ts": parsed["last_activity_ts"],
            "video_title": parsed["video_title"],
            "video_category": parsed["video_category"],
        }
        prev = by_vid.get(vid)
        if not prev or entry["last_activity_ts"] >= prev["last_activity_ts"]:
            by_vid[vid] = entry
    return by_vid, job_id_to_vid


def _read_result_eval_cached(zpath: Path, st_mtime_ns: int, st_size: int) -> dict | None:
    key = (str(zpath.resolve()), st_mtime_ns, st_size)
    with _GEMINI_RESULT_CACHE_LOCK:
        if key in _GEMINI_RESULT_CACHE:
            return _GEMINI_RESULT_CACHE[key]
    eval_data = None
    try:
        with zipfile.ZipFile(zpath, "r") as zf:
            if "evaluation.json" in zf.namelist():
                eval_data = json.loads(zf.read("evaluation.json").decode("utf-8"))
    except Exception:
        eval_data = None
    with _GEMINI_RESULT_CACHE_LOCK:
        if len(_GEMINI_RESULT_CACHE) > 2048:
            _GEMINI_RESULT_CACHE.clear()
        _GEMINI_RESULT_CACHE[key] = eval_data
    return eval_data


def scan_gemini_results(job_id_to_vid: dict[str, str] | None = None) -> dict[str, dict]:
    """Scan VideoQA_Validation_Workflow/results/*_results.zip keyed by canonical video_id."""
    by_vid: dict[str, dict] = {}
    if not RESULTS_DIR.is_dir():
        return by_vid
    jmap = job_id_to_vid or {}

    for zpath in sorted(RESULTS_DIR.glob("*.zip")):
        try:
            st = zpath.stat()
        except OSError:
            continue
        vid = None
        m_jid = JOB_ID_IN_NAME_RE.search(zpath.name)
        if m_jid and m_jid.group(1) in jmap:
            vid = jmap[m_jid.group(1)]

        eval_data = _read_result_eval_cached(zpath, st.st_mtime_ns, st.st_size)
        if not vid and isinstance(eval_data, dict) and eval_data.get("video_id"):
            vid = str(eval_data["video_id"])
        if not vid:
            vid = extract_video_id(zpath.name)
        if not vid:
            continue
        entry = {
            "filename": zpath.name,
            "size": st.st_size,
            "mtime": fmt_mtime(st.st_mtime),
            "mtime_ts": st.st_mtime,
            "evaluation": eval_data,
            "status": (eval_data or {}).get("status", "unknown"),
            "passing_models": (eval_data or {}).get("passing_models") or [],
        }
        prev = by_vid.get(vid)
        if not prev or entry["mtime_ts"] >= prev["mtime_ts"]:
            by_vid[vid] = entry
    return by_vid


def scan_local_deliveries() -> tuple[dict[str, dict], list[dict], dict[str, str]]:
    """Scan deliveries/ and delivery_receipts/.

    Returns (by_vid, all_receipts, output_name_to_vid).
    """
    by_vid: dict[str, dict] = {}
    all_receipts: list[dict] = []
    output_name_to_vid: dict[str, str] = {}
    if RECEIPTS_DIR.is_dir():
        for p in sorted(RECEIPTS_DIR.glob("*.json")):
            data = read_json_safe(p)
            if isinstance(data, dict):
                all_receipts.append(data)
                vid = str(data.get("video_id") or "").strip()
                if vid:
                    out_name = Path(data["output"]).name if data.get("output") else ""
                    zip_path = DELIVERIES_DIR / out_name if out_name else None
                    if zip_path and not zip_path.is_file() and data.get("output"):
                        cand = Path(str(data["output"]))
                        zip_path = cand if cand.is_file() else None
                    if out_name:
                        output_name_to_vid[out_name] = vid
                    by_vid[vid] = {
                        "receipt_file": p.name,
                        "status": data.get("status"),
                        "source": data.get("source", ""),
                        "video_title": data.get("video_title", ""),
                        "video_category": data.get("video_category", ""),
                        "case_acceptance": data.get("case_acceptance"),
                        "platform_test": data.get("platform_test"),
                        "output_name": out_name,
                        "inner_sha256": data.get("inner_sha256", ""),
                        "zip_path": str(zip_path) if (zip_path and zip_path.is_file()) else "",
                    }
    if DELIVERIES_DIR.is_dir():
        for z in sorted(DELIVERIES_DIR.glob("*.zip")):
            meta = read_zip_card_meta_cached(z)
            vid = meta.get("video_id") or output_name_to_vid.get(z.name) or extract_video_id(z.name)
            if vid:
                output_name_to_vid.setdefault(z.name, vid)
            if vid and vid not in by_vid:
                by_vid[vid] = {
                    "output_name": z.name,
                    "video_title": meta.get("video_title", ""),
                    "video_category": meta.get("video_category", ""),
                    "size": z.stat().st_size,
                    "mtime": fmt_mtime(z.stat().st_mtime),
                    "zip_path": str(z),
                }
    return by_vid, all_receipts, output_name_to_vid


def match_drive_file_with_kind(
    vid: str,
    title: str,
    local_deliv: dict | None,
    drive_files: list[dict],
) -> tuple[dict | None, str]:
    """Match a Google Drive file and return (file_dict, match_kind)."""
    expected_name = (local_deliv or {}).get("output_name", "")
    for f in drive_files:
        if expected_name and f["name"] == expected_name:
            return f, "exact_name"
    for f in drive_files:
        if f.get("video_id") == vid:
            return f, "video_id"
    for f in drive_files:
        if title and len(title) >= 4 and title.lower() in f["name"].lower():
            return f, "title_fuzzy"
    return None, "none"


def match_drive_file(vid: str, title: str, local_deliv: dict | None, drive_files: list[dict]) -> dict | None:
    df, _ = match_drive_file_with_kind(vid, title, local_deliv, drive_files)
    return df


def classify_drive_sync(
    local_d: dict | None,
    delivery_audit: dict | None,
    drive_file: dict | None,
    match_kind: str,
) -> dict:
    """Distinguish truly synced cloud deliveries from fuzzy/different-version/pending-local packages."""
    has_local = bool(local_d and (local_d.get("zip_path") or local_d.get("output_name")))
    local_size = int((delivery_audit or {}).get("zip_size") or (local_d or {}).get("size") or 0)
    if not local_size and local_d and local_d.get("zip_path"):
        try:
            local_size = Path(local_d["zip_path"]).stat().st_size
        except OSError:
            local_size = 0
    drive_size = int((drive_file or {}).get("size") or 0)
    pending_count = int((delivery_audit or {}).get("pending_count") or 0)
    local_name = (delivery_audit or {}).get("zip_name") or (local_d or {}).get("output_name") or ""
    drive_name = (drive_file or {}).get("name") or ""

    if not drive_file:
        return {
            "state": "not_uploaded",
            "synced": False,
            "match_kind": "none",
            "local_name": local_name,
            "drive_name": "",
            "local_size": local_size,
            "drive_size": 0,
            "pending_count": pending_count,
            "message": "",
        }

    if not has_local:
        return {
            "state": "synced",
            "synced": True,
            "match_kind": match_kind,
            "local_name": "",
            "drive_name": drive_name,
            "local_size": 0,
            "drive_size": drive_size,
            "pending_count": 0,
            "message": "云盘已交付",
        }

    same_name = bool(local_name and drive_name and local_name == drive_name)
    same_size = bool(local_size > 0 and drive_size > 0 and local_size == drive_size)

    if same_name and pending_count == 0 and (same_size or local_size == 0 or drive_size == 0):
        return {
            "state": "synced",
            "synced": True,
            "match_kind": match_kind,
            "local_name": local_name,
            "drive_name": drive_name,
            "local_size": local_size,
            "drive_size": drive_size,
            "pending_count": 0,
            "message": "本地交付包与云盘一致",
        }

    if not same_name or (local_size > 0 and drive_size > 0 and not same_size):
        reason_parts = []
        if not same_name:
            reason_parts.append(f"云盘已有同标题包「{drive_name}」")
        if local_size > 0 and drive_size > 0 and not same_size:
            reason_parts.append(
                f"大小不同（本地 {local_size / 1024 / 1024:.1f} MB vs 云盘 {drive_size / 1024 / 1024:.1f} MB）"
            )
        if pending_count > 0:
            reason_parts.append(f"当前本地包尚有 {pending_count} 条待审核未通过门禁")
        return {
            "state": "version_mismatch",
            "synced": False,
            "match_kind": match_kind,
            "local_name": local_name,
            "drive_name": drive_name,
            "local_size": local_size,
            "drive_size": drive_size,
            "pending_count": pending_count,
            "message": "；".join(reason_parts) or "本地包与云盘版本不同，当前本地包未上传",
        }

    # Same name & size, but local package still has pending review items
    return {
        "state": "pending_local",
        "synced": False,
        "match_kind": match_kind,
        "local_name": local_name,
        "drive_name": drive_name,
        "local_size": local_size,
        "drive_size": drive_size,
        "pending_count": pending_count,
        "message": f"云盘虽有同名文件，但当前本地包仍有 {pending_count} 条待审项，请审改后重新同步",
    }


def load_latest_tasks_index(remote_api: RemoteApiService | None) -> tuple[dict[str, dict], dict[str, dict], dict[str, dict]]:
    """Index latest non-deleted DB task by video_id, workflow_job_id, and filename."""
    by_vid: dict[str, dict] = {}
    by_wf: dict[str, dict] = {}
    by_fn: dict[str, dict] = {}
    if remote_api is None:
        return by_vid, by_wf, by_fn
    try:
        tasks = remote_api.store.list_all_tasks(include_deleted=False)
    except Exception:
        return by_vid, by_wf, by_fn
    for t in tasks:
        # tasks are ordered by id DESC, so setdefault keeps the latest task
        vid = str(t.get("video_id") or "").strip()
        wf_id = str(t.get("workflow_job_id") or "").strip()
        sfn = str(t.get("saved_filename") or "").strip()
        ofn = str(t.get("original_filename") or "").strip()
        if vid:
            by_vid.setdefault(vid, t)
        if wf_id:
            by_wf.setdefault(wf_id, t)
        if sfn:
            by_fn.setdefault(sfn, t)
        if ofn:
            by_fn.setdefault(ofn, t)
    return by_vid, by_wf, by_fn


def build_video_model_matrix(
    job: dict | None,
    res: dict | None,
    task_info: dict | None,
    eval_config: dict | None,
    delivery_audit: dict | None = None,
) -> tuple[list[dict], dict]:
    """Build per-model 4-slot status matrix (Neon, Argon, Carbon, Opus 5.5) + eval_meta.

    Falls back to (and merges) real per-model scores & rollout trajectories directly from
    the uploaded/local pi delivery ZIP whenever local workflow jobs/ records are absent.
    """
    job_models = (job or {}).get("models") or {}
    delivery_models = (delivery_audit or {}).get("model_rounds") or {}

    # Merge models: local job_models take precedence for live/local runs;
    # delivery_models fill in models present inside an uploaded/packaged delivery ZIP.
    effective_models: dict[str, list[dict]] = {}
    model_sources: dict[str, str] = {}
    for m, rlist in job_models.items():
        effective_models[m] = list(rlist or [])
        model_sources[m] = "workflow_job"
    for m, rlist in delivery_models.items():
        if m not in effective_models or not effective_models[m]:
            effective_models[m] = list(rlist or [])
            model_sources[m] = "delivery_zip"

    from_delivery_only = bool(not job and not task_info and delivery_models)

    job_invoked = list((job or {}).get("invoked_models") or (job or {}).get("execution_models") or list(job_models.keys()))
    task_models = list((task_info or {}).get("eval_models") or [])
    default_models = list((eval_config or {}).get("models") or [])

    has_job = bool(job) or bool(delivery_models)
    invoked: list[str] = []
    for m in job_invoked + task_models + list(delivery_models.keys()):
        if m and m not in invoked:
            invoked.append(m)
    planned_models = invoked or default_models
    target_rounds = int(
        (job or {}).get("target_rounds")
        or (task_info or {}).get("eval_rounds")
        or (max((len(v) for v in delivery_models.values()), default=0) if from_delivery_only else 0)
        or (eval_config or {}).get("rounds")
        or 2
    )
    if target_rounds < 2:
        target_rounds = 2
    skipped = compute_skipped_eval_models(invoked) if invoked else compute_skipped_eval_models(planned_models)

    outcome = (res or {}).get("evaluation") or (job or {}).get("outcome") or {}
    auto_outcomes = outcome.get("automatic_round_outcomes") if isinstance(outcome, dict) else {}
    if not isinstance(auto_outcomes, dict):
        auto_outcomes = {}
    passing_models = set(outcome.get("passing_models") or []) if isinstance(outcome, dict) else set()

    task_status = str((task_info or {}).get("status") or "")

    # Preserve canonical catalog order plus any custom model present in effective_models
    ordered_ids = list(KNOWN_EVAL_MODEL_IDS)
    for m in list(effective_models.keys()) + list(invoked):
        if m not in ordered_ids:
            ordered_ids.append(m)
    meta_by_id = {m["id"]: m for m in KNOWN_EVAL_MODELS}

    matrix: list[dict] = []
    for mid in ordered_ids:
        mmeta = meta_by_id.get(mid, {"id": mid, "label": mid, "short": mid.upper()})
        rounds = list(effective_models.get(mid) or [])
        is_invoked = (mid in effective_models) or (mid in invoked)
        src_kind = model_sources.get(mid, "workflow_job")

        if rounds:
            total_correct = sum(int(r.get("correct") or 0) for r in rounds)
            total_incorrect = sum(int(r.get("incorrect") or 0) for r in rounds)
            total_scored = total_correct + total_incorrect
            total_running = sum(int(r.get("running") or 0) for r in rounds)
            total_error = sum(int(r.get("error") or 0) for r in rounds)
            total_traj = sum(int(r.get("trajectory_pairs") or 0) for r in rounds)
            total_pend_audit = sum(int(r.get("pending_audit") or 0) for r in rounds)
            rounds_done = sum(1 for r in rounds if int(r.get("total") or 0) > 0 and int(r.get("done") or 0) >= int(r.get("total") or 0))
            acc_pct = round(total_correct / total_scored * 100.0, 1) if total_scored > 0 else None

            if src_kind == "delivery_zip":
                src_note = f"交付包轨迹 {total_traj} 条" if total_traj > 0 else "来自交付包评分表"
                audit_suffix = f" · {total_pend_audit} 条待审" if total_pend_audit > 0 else ""
                if rounds_done >= target_rounds:
                    all_fail = all(int(r.get("incorrect") or 0) > 0 for r in rounds[:target_rounds])
                    if all_fail:
                        st = "passed"
                        st_label = f"达标（{src_note}，{rounds_done} 轮均未全对{audit_suffix}）"
                    else:
                        st = "failed"
                        st_label = f"未达标（{src_note}，存在全对轮次{audit_suffix}）"
                elif total_scored > 0:
                    st = "partial"
                    st_label = f"交付包记录（{src_note}，{rounds_done}/{target_rounds} 轮{audit_suffix}）"
                else:
                    st = "partial"
                    st_label = f"交付包轨迹（{src_note}，待评分）"
            else:
                pair = auto_outcomes.get(mid)
                if mid in passing_models:
                    st, st_label = "passed", f"达标（R1-R{target_rounds} 均未全对）"
                elif isinstance(pair, list) and pair and all(x in ("success", "failure") for x in pair):
                    if all(x == "failure" for x in pair):
                        st, st_label = "passed", f"达标（{len(pair)} 轮均未全对）"
                    else:
                        st, st_label = "failed", "未达标（存在全对轮次）"
                elif total_running > 0:
                    st, st_label = "running", f"评测中（已完成 {rounds_done}/{target_rounds} 轮）"
                elif rounds_done >= target_rounds:
                    all_fail = all(int(r.get("incorrect") or 0) > 0 for r in rounds[:target_rounds])
                    if all_fail:
                        st, st_label = "passed", f"达标（{rounds_done}/{target_rounds} 轮均未全对）"
                    else:
                        st, st_label = "failed", "未达标（有轮次全对）"
                elif total_error > 0:
                    st, st_label = "error", f"部分报错（错误 {total_error}）"
                else:
                    st, st_label = "partial", f"进行中（{rounds_done}/{target_rounds} 轮）"

            matrix.append({
                "model": mid,
                "label": mmeta["label"],
                "short": mmeta["short"],
                "invoked": True,
                "source": src_kind,
                "state": st,
                "state_label": st_label,
                "rounds_done": rounds_done,
                "rounds_target": target_rounds,
                "total_correct": total_correct,
                "total_incorrect": total_incorrect,
                "total_scored": total_scored,
                "accuracy_pct": acc_pct,
                "trajectory_pairs": total_traj,
                "rounds": rounds,
            })
        elif is_invoked:
            if task_status == "paused":
                st, st_label = "paused", "已暂停（待启动）"
            elif task_status == "running":
                st, st_label = "running", "准备 / 抽帧中"
            else:
                st, st_label = "queued", "待调用（排队中）"
            matrix.append({
                "model": mid,
                "label": mmeta["label"],
                "short": mmeta["short"],
                "invoked": True,
                "source": "workflow_job",
                "state": st,
                "state_label": st_label,
                "rounds_done": 0,
                "rounds_target": target_rounds,
                "total_correct": 0,
                "total_incorrect": 0,
                "total_scored": 0,
                "accuracy_pct": None,
                "rounds": [],
            })
        elif not has_job and not invoked and mid in planned_models:
            # Not started yet (queued or paused) and inheriting global eval_config
            if task_status == "paused":
                st, st_label = "paused", "已暂停（按当前配置将调用）"
            else:
                st, st_label = "queued", "待调用（继承全局配置）"
            matrix.append({
                "model": mid,
                "label": mmeta["label"],
                "short": mmeta["short"],
                "invoked": True,
                "source": "global_default",
                "state": st,
                "state_label": st_label,
                "rounds_done": 0,
                "rounds_target": target_rounds,
                "total_correct": 0,
                "total_incorrect": 0,
                "total_scored": 0,
                "accuracy_pct": None,
                "rounds": [],
            })
        else:
            matrix.append({
                "model": mid,
                "label": mmeta["label"],
                "short": mmeta["short"],
                "invoked": False,
                "source": "delivery_zip" if from_delivery_only else "workflow_job",
                "state": "skipped",
                "state_label": "交付包未包含此模型" if from_delivery_only else "已跳过 / 未调用",
                "rounds_done": 0,
                "rounds_target": target_rounds,
                "total_correct": 0,
                "total_incorrect": 0,
                "total_scored": 0,
                "accuracy_pct": None,
                "rounds": [],
            })

    target_name = (
        (job or {}).get("input_filename")
        or (task_info or {}).get("saved_filename")
        or (delivery_audit or {}).get("zip_name")
        or "<zip>"
    )
    cli_command = (
        ""
        if from_delivery_only
        else (
            (job or {}).get("cli_command")
            or (task_info or {}).get("cli_command")
            or build_workflow_cli_preview("start", target_name, planned_models, target_rounds)
        )
    )
    eval_meta = {
        "invoked_models": invoked if has_job or invoked else planned_models,
        "skipped_models": skipped,
        "target_rounds": target_rounds,
        "gemini_fps": (job or {}).get("gemini_fps") or (task_info or {}).get("eval_gemini_fps") or (eval_config or {}).get("gemini_fps") or 0.25,
        "cli_command": cli_command,
        "job_id": (job or {}).get("job_id") or "",
        "job_state": ("delivery_zip" if from_delivery_only else ((job or {}).get("state") or task_status or "")),
        "inherited_global": not has_job and not invoked,
        "from_delivery_zip": from_delivery_only,
        "delivery_zip_name": (delivery_audit or {}).get("zip_name") or "",
    }
    return matrix, eval_meta


def build_video_retry_info(
    job: dict | None,
    res: dict | None,
    task_info: dict | None,
    inbox: dict | None,
    model_matrix: list[dict],
    *,
    is_running: bool,
    has_local_delivery: bool = False,
) -> dict:
    """Compute whether a video has technical failures / incomplete rounds eligible for queued retry.

    Normal difficulty failures (result_fail where models completed all rounds cleanly with 0 errors)
    and already-packaged local deliveries are explicitly excluded.
    """
    task_status = str((task_info or {}).get("status") or "")
    job_state = str((job or {}).get("state") or "")
    already_active = bool(is_running or task_status in ("queued", "running"))
    has_result_zip = bool(res and res.get("status") in ("pass", "fail"))
    error_calls = int((job or {}).get("error_calls") or 0)
    if has_local_delivery:
        return {
            "can_retry": False,
            "already_active": already_active,
            "is_normal_difficulty_fail": False,
            "mode": None,
            "reason": "",
            "retryable_models": [],
            "all_invoked_models": [str(mm.get("model") or "") for mm in model_matrix if mm.get("invoked")],
            "workflow_job_id": (job or {}).get("job_id") or "",
            "error_calls": error_calls,
        }

    retryable_models: list[str] = []
    retryable_labels: list[str] = []
    all_invoked: list[str] = []
    for mm in model_matrix:
        if not mm.get("invoked"):
            continue
        mid = str(mm.get("model") or "")
        all_invoked.append(mid)
        st = str(mm.get("state") or "")
        rounds = mm.get("rounds") or []
        has_err = st == "error" or any(int(r.get("error") or 0) > 0 for r in rounds)
        incomplete = bool(
            job
            and not has_result_zip
            and (
                st == "partial"
                or int(mm.get("rounds_done") or 0) < int(mm.get("rounds_target") or 2)
            )
        )
        if has_err or incomplete:
            retryable_models.append(mid)
            short = str(mm.get("short") or mid)
            if has_err:
                retryable_labels.append(f"{short} 有报错")
            else:
                retryable_labels.append(f"{short} 未跑满({mm.get('rounds_done', 0)}/{mm.get('rounds_target', 2)}轮)")

    is_normal_difficulty_fail = bool(
        has_result_zip
        and res.get("status") == "fail"
        and error_calls == 0
        and not retryable_models
    )
    is_tech_failed_state = bool(
        (job_state in ("blocked", "partial", "stopped", "received", "prepared") and not has_result_zip)
        or (task_status in ("failed", "interrupted") and not has_result_zip)
    )

    mode: str | None = None
    reason = ""
    if job and (retryable_models or is_tech_failed_state) and not is_normal_difficulty_fail:
        if job.get("has_plan"):
            mode = "resume_retry"
            if retryable_labels:
                reason = "；".join(retryable_labels) + "（仅补跑失败/未完成题，保留已成功结果）"
            else:
                reason = f"任务状态 {job_state or task_status}，可续跑补全失败题"
        else:
            mode = "reprepare_resume"
            err_snippet = str(job.get("error") or (task_info or {}).get("error") or "").strip().splitlines()
            first_err = err_snippet[-1][:80] if err_snippet else "预处理未完成"
            reason = f"预处理失败（{first_err}），将无损归档残缺目录并重新准备评测"
    elif (not job) and inbox and task_status in ("failed", "interrupted") and not has_result_zip:
        mode = "fresh_start"
        reason = "上次入队启动失败，可重新排队执行"

    can_retry = bool(mode is not None and not already_active and not is_normal_difficulty_fail)
    return {
        "can_retry": can_retry,
        "already_active": already_active,
        "is_normal_difficulty_fail": is_normal_difficulty_fail,
        "mode": mode,
        "reason": reason,
        "retryable_models": retryable_models,
        "all_invoked_models": all_invoked,
        "workflow_job_id": (job or {}).get("job_id") or "",
        "error_calls": error_calls,
    }


def build_overview(
    remote_api: RemoteApiService | None = None,
    question_editor: QuestionEditorService | None = None,
) -> dict:
    procs = get_running_processes()
    eval_config = None
    queue_counts = {"running": 0, "queued": 0, "paused": 0, "completed": 0, "interrupted": 0, "failed": 0}
    worker_status = None
    if remote_api is not None:
        eval_config = remote_api.get_eval_config()
        queue_counts = dict(eval_config.get("queue_counts") or queue_counts)
        ws = eval_config.get("worker") or remote_api.get_worker_status()
        worker_status = ws
        procs["worker_running"] = bool(ws.get("running"))
        procs["queued_tasks"] = int(ws.get("queued_tasks") or 0)
        procs["paused_tasks"] = int(queue_counts.get("paused", 0))

    task_vid_map = load_task_video_id_map(remote_api)
    tasks_by_vid, tasks_by_wf, tasks_by_fn = load_latest_tasks_index(remote_api)
    drive = DRIVE_CACHE.snapshot()
    jobs, job_id_to_vid = scan_gemini_jobs(task_vid_map)
    results = scan_gemini_results(job_id_to_vid)
    pi_runs = scan_pi_runs()
    local_delivs, _, output_name_to_vid = scan_local_deliveries()

    recheck_states: dict[str, dict] = {}
    if question_editor is not None:
        recheck_states = question_editor.get_recheck_states()
    elif PI_RECHECK_STATE_FILE.is_file():
        raw_rc = read_json_safe(PI_RECHECK_STATE_FILE)
        if isinstance(raw_rc, dict):
            recheck_states = raw_rc

    # Enrich Google Drive file list with true video_id from local delivery receipts
    for df in drive.get("files") or []:
        true_vid = output_name_to_vid.get(df.get("name", ""))
        if true_vid:
            df["video_id"] = true_vid

    # Collect all video IDs from inbox using 4-tier canonical resolver (zero silent collisions)
    inbox_by_vid: dict[str, dict] = {}
    if INBOX_DIR.is_dir():
        for z in sorted(INBOX_DIR.glob("*.zip")):
            vid, zmeta = resolve_inbox_video_id(z, task_vid_map)
            if not vid:
                continue
            st = z.stat()
            entry = {
                "filename": z.name,
                "size": st.st_size,
                "mtime": fmt_mtime(st.st_mtime),
                "mtime_ts": st.st_mtime,
                "category": zmeta.get("video_category") or extract_category_from_filename(z.name),
                "video_title": zmeta.get("video_title") or "",
            }
            prev = inbox_by_vid.get(vid)
            # If duplicate versions share a video_id, prefer the one matching active job or newer mtime
            if not prev or (
                (vid in jobs and jobs[vid].get("input_filename") == z.name)
                or (
                    not (vid in jobs and jobs[vid].get("input_filename") == prev["filename"])
                    and entry["mtime_ts"] >= prev["mtime_ts"]
                )
            ):
                inbox_by_vid[vid] = entry

    all_vids = sorted(
        set(inbox_by_vid) | set(jobs) | set(results) | set(pi_runs) | set(local_delivs) | set(recheck_states) | set(tasks_by_vid),
        key=lambda x: (0, int(x)) if x.isdigit() else (1, x),
    )

    active_cmds = " ".join(w["cmd"] for w in procs["workflows"])

    videos: list[dict] = []
    kpi = Counter()

    for vid in all_vids:
        inbox = inbox_by_vid.get(vid)
        job = jobs.get(vid)
        res = results.get(vid)
        runs = pi_runs.get(vid, [])
        latest_pi = runs[0] if runs else None
        local_d = local_delivs.get(vid)
        recheck = recheck_states.get(vid)
        raw_task = (
            (tasks_by_wf.get(job["job_id"]) if job and job.get("job_id") else None)
            or tasks_by_vid.get(vid)
            or (tasks_by_fn.get(inbox["filename"]) if inbox and inbox.get("filename") else None)
            or (tasks_by_fn.get(job["input_filename"]) if job and job.get("input_filename") else None)
        )
        task_info = (
            {
                "task_id": raw_task.get("task_id"),
                "status": raw_task.get("status"),
                "batch_tag": raw_task.get("batch_tag"),
                "saved_filename": raw_task.get("saved_filename"),
                "eval_models": raw_task.get("eval_models"),
                "eval_rounds": raw_task.get("eval_rounds"),
                "eval_gemini_fps": raw_task.get("eval_gemini_fps"),
                "cli_command": raw_task.get("cli_command"),
                "error": raw_task.get("error"),
                "updated_at": raw_task.get("updated_at"),
            }
            if raw_task
            else None
        )

        title = (
            (local_d or {}).get("video_title")
            or (latest_pi or {}).get("video_title")
            or (job or {}).get("video_title")
            or (inbox or {}).get("video_title")
            or (inbox or {}).get("filename")
            or (task_info or {}).get("saved_filename")
            or (local_d or {}).get("output_name")
            or f"视频 {vid}"
        )
        category = (
            (local_d or {}).get("video_category")
            or (latest_pi or {}).get("video_category")
            or (job or {}).get("video_category")
            or (inbox or {}).get("category")
            or ""
        )

        drive_file, drive_match_kind = match_drive_file_with_kind(vid, title, local_d, drive.get("files", []))
        has_local_delivery = bool(local_d and (local_d.get("zip_path") or local_d.get("output_name")))

        delivery_audit = None
        if local_d and local_d.get("zip_path"):
            delivery_audit = inspect_delivery_summary(Path(local_d["zip_path"]))
            if delivery_audit and delivery_audit.get("pending_count", 0) > 0:
                kpi["pending_review_videos"] += 1
                kpi["pending_review_items"] += int(delivery_audit["pending_count"])

        drive_sync = classify_drive_sync(local_d, delivery_audit, drive_file, drive_match_kind)
        is_drive_synced = bool(drive_sync["synced"])

        # Check if recheck was actively triggered after any prior pi pass / upload
        recheck_active = bool(recheck)
        recheck_run = next((r for r in runs if recheck and r.get("run_id") == recheck.get("run_id")), None)
        if recheck_active and recheck_run and recheck_run.get("pi_state") == "passed":
            # New pi recheck run itself reached passed!
            recheck_active = False

        # Compute 5-stage status
        # Stage 1: Inbox
        s1 = (
            {"status": "done", "text": "已入库"}
            if (inbox or job or res or has_local_delivery or latest_pi)
            else {"status": "pending", "text": "未入库"}
        )

        # Stage 2: Multi-model Evaluation Test
        job_running = bool(
            job and (
                (job["input_filename"] and job["input_filename"] in active_cmds)
                or (job["job_id"] and job["job_id"] in active_cmds)
            )
        )
        is_paused_task = bool(task_info and task_info.get("status") == "paused" and not job_running)
        if res and res["status"] == "pass":
            s2 = {"status": "done", "text": "模型测试通过"}
        elif res and res["status"] != "pass":
            s2 = {"status": "failed", "text": f"未通过 ({res['status']})"}
        elif has_local_delivery and not job_running:
            s2 = {"status": "done", "text": "已完成（pi 成品包）"}
        elif job_running:
            pct = int(round(job["ok_calls"] / job["total_calls"] * 100)) if job and job["total_calls"] else 0
            s2 = {"status": "running", "text": f"测试中 {pct}%"}
        elif job:
            pct = int(round(job["ok_calls"] / job["total_calls"] * 100)) if job["total_calls"] else 0
            s2 = {"status": "running" if pct > 0 else ("warn" if is_paused_task else "queued"), "text": f"进度 {pct}%" if pct > 0 else ("已暂停待启动" if is_paused_task else "已建任务")}
        elif is_paused_task:
            s2 = {"status": "warn", "text": "已暂停待启动"}
        else:
            s2 = {"status": "queued", "text": "排队等待"}

        # Stage 3: pi 1.6.12 QC
        if recheck_active:
            rc_st = str((recheck or {}).get("status") or "running")
            rc_txt = str((recheck or {}).get("stage_text") or "已回 pi 1.6.12 质检")
            if recheck_run and recheck_run.get("pi_state") in ("rejected", "auditing_reject"):
                s3 = {"status": "warn", "text": recheck_run["pi_label"]}
            elif recheck_run and recheck_run.get("pi_state") == "auditing":
                s3 = {"status": "running", "text": recheck_run["pi_label"]}
            elif rc_st == "failed":
                s3 = {"status": "failed", "text": rc_txt}
            else:
                s3 = {"status": "running", "text": rc_txt}
        elif latest_pi:
            pst = latest_pi["pi_state"]
            if pst == "passed":
                s3 = {"status": "done", "text": "pi 通过"}
            elif pst in ("rejected", "auditing_reject"):
                s3 = {"status": "warn", "text": latest_pi["pi_label"]}
            elif pst == "failed":
                s3 = {"status": "failed", "text": latest_pi["pi_label"]}
            else:
                s3 = {"status": "running", "text": latest_pi["pi_label"]}
        elif has_local_delivery:
            s3 = {"status": "done", "text": "pi 通过"}
        elif res and res["status"] == "pass":
            s3 = {"status": "queued", "text": "待 Gemini 质检"}
        elif res and res["status"] != "pass":
            s3 = {"status": "skipped", "text": "第②步未过跳过"}
        else:
            s3 = {"status": "pending", "text": "待第②步通过"}

        # Stage 4: Fix & Pack
        if recheck_active:
            if (recheck or {}).get("status") == "failed" or (
                recheck_run and recheck_run.get("pi_state") in ("rejected", "auditing_reject")
            ):
                s4 = {"status": "warn", "text": "需修复后重测"}
            else:
                s4 = {"status": "pending", "text": "待复检后装包"}
        elif has_local_delivery:
            s4 = {"status": "done", "text": "已打包"}
        elif latest_pi and latest_pi["pi_state"] in ("rejected", "auditing_reject"):
            s4 = {"status": "warn", "text": "需修复后重测"}
        elif latest_pi and latest_pi["pi_state"] == "passed":
            s4 = {"status": "running", "text": "待装包"}
        else:
            s4 = {"status": "pending", "text": "未开始"}

        # Stage 5: Google Drive Delivery
        if recheck_active:
            s5 = {"status": "pending", "text": "待复检后上传"}
        elif is_drive_synced:
            s5 = {"status": "done", "text": "已传云盘"}
        elif drive_file and drive_sync["state"] in ("version_mismatch", "pending_local"):
            s5 = {
                "status": "warn",
                "text": "云盘有异版/本地待审" if drive_sync["pending_count"] > 0 else "云盘有异版/待同步",
            }
        elif has_local_delivery:
            s5 = {"status": "warn", "text": "待上传云盘"}
        else:
            s5 = {"status": "pending", "text": "待上传"}

        # Overall bucket for KPI cards & status filter tags
        if recheck_active:
            if (recheck or {}).get("status") == "failed" or (
                recheck_run and recheck_run.get("pi_state") in ("rejected", "auditing_reject")
            ):
                overall = "needs_fix"
                overall_label = (recheck_run or {}).get("pi_label") or str((recheck or {}).get("stage_text") or "pi 复检未通过")
            else:
                overall = "pi_running"
                overall_label = str((recheck or {}).get("stage_text") or "已回到 pi 1.6.12 质检")
        elif is_drive_synced:
            overall = "delivered"
            overall_label = "已传云盘交付"
        elif has_local_delivery:
            overall = "ready_upload"
            if drive_file and drive_sync["state"] in ("version_mismatch", "pending_local"):
                overall_label = "本地包待审/与云盘版本不同" if drive_sync["pending_count"] > 0 else "本地包与云盘版本不同，待同步"
            else:
                overall_label = "前四步已完成，待上传云盘"
        elif latest_pi and latest_pi["pi_state"] in ("rejected", "auditing_reject"):
            overall = "needs_fix"
            overall_label = "pi 发现问题，待修复"
        elif latest_pi:
            overall = "pi_running"
            overall_label = latest_pi["pi_label"]
        elif res and res["status"] == "pass":
            overall = "gemini_passed"
            overall_label = "模型测试通过，待 Gemini 质检"
        elif res and res["status"] != "pass":
            overall = "gemini_failed"
            overall_label = "模型测试未通过"
        elif job_running or (job and job["ok_calls"] > 0):
            overall = "gemini_running"
            overall_label = "模型测试中"
        elif is_paused_task:
            overall = "paused"
            overall_label = "已暂停，待确认模型参数后启动"
        else:
            overall = "queued"
            overall_label = "排队等待测试"

        kpi["total"] += 1
        kpi[overall] += 1

        is_running = bool(
            job_running
            or (recheck_active and str((recheck or {}).get("status") or "") == "running")
        )
        model_matrix, eval_meta = build_video_model_matrix(
            job, res, task_info, eval_config, delivery_audit=delivery_audit
        )
        retry_info = build_video_retry_info(
            job, res, task_info, inbox, model_matrix,
            is_running=is_running,
            has_local_delivery=has_local_delivery,
        )
        if retry_info["can_retry"]:
            kpi["retryable_videos"] += 1

        videos.append({
            "video_id": vid,
            "title": title,
            "category": category,
            "overall": overall,
            "overall_label": overall_label,
            "is_running": is_running,
            "stages": [s1, s2, s3, s4, s5],
            "inbox": inbox,
            "task_info": task_info,
            "model_matrix": model_matrix,
            "eval_meta": eval_meta,
            "retry_info": retry_info,
            "gemini_job": job,
            "gemini_result": res,
            "pi_latest": latest_pi,
            "pi_runs_count": len(runs),
            "local_delivery": local_d,
            "delivery_audit": delivery_audit,
            "drive_file": drive_file,
            "drive_sync": drive_sync,
            "recheck_state": recheck,
        })

    return {
        "generated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "processes": procs,
        "worker": worker_status,
        "queue_counts": queue_counts,
        "eval_config": eval_config,
        "drive": drive,
        "kpi": {
            "total": kpi["total"],
            "queued": kpi["queued"],
            "paused": kpi["paused"],
            "gemini_running": kpi["gemini_running"],
            "gemini_passed": kpi["gemini_passed"],
            "gemini_failed": kpi["gemini_failed"],
            "pi_running": kpi["pi_running"],
            "needs_fix": kpi["needs_fix"],
            "ready_upload": kpi["ready_upload"],
            "delivered": kpi["delivered"],
            "pending_review_videos": kpi["pending_review_videos"],
            "pending_review_items": kpi["pending_review_items"],
            "retryable_videos": kpi["retryable_videos"],
        },
        "videos": videos,
    }


class OverviewCache:
    """Short-TTL, single-flight cache for build_overview() and pre-serialized JSON bytes."""

    def __init__(self, ttl_sec: float = 3.0) -> None:
        self.ttl_sec = max(0.0, float(ttl_sec))
        self._cond = threading.Condition()
        self._building = False
        self._generation = 0
        self._scope: tuple | None = None
        self._built_ts = 0.0
        self._data: dict | None = None
        self._json_bytes: bytes = b"{}"

    def _make_scope(
        self,
        remote_api: RemoteApiService | None,
        question_editor: QuestionEditorService | None,
    ) -> tuple:
        return (
            str(INBOX_DIR),
            str(JOBS_DIR),
            str(RESULTS_DIR),
            str(DELIVERY_RUNS_DIR),
            str(DELIVERIES_DIR),
            str(RECEIPTS_DIR),
            str(PI_RECHECK_STATE_FILE),
            id(remote_api),
            id(question_editor),
        )

    def invalidate(self) -> None:
        with self._cond:
            self._generation += 1
            self._built_ts = 0.0

    def _get(
        self,
        remote_api: RemoteApiService | None = None,
        question_editor: QuestionEditorService | None = None,
    ) -> tuple[dict, bytes]:
        scope = self._make_scope(remote_api, question_editor)
        with self._cond:
            while True:
                now = time.monotonic()
                if (
                    self._data is not None
                    and self._scope == scope
                    and self.ttl_sec > 0
                    and (now - self._built_ts) < self.ttl_sec
                ):
                    return self._data, self._json_bytes
                if self._building:
                    self._cond.wait(timeout=30.0)
                    continue
                self._building = True
                self._scope = scope
                start_gen = self._generation
                break

        try:
            data = build_overview(remote_api=remote_api, question_editor=question_editor)
            raw = json.dumps(data, ensure_ascii=False).encode("utf-8")
        except Exception:
            with self._cond:
                self._building = False
                self._cond.notify_all()
            raise

        with self._cond:
            self._data = data
            self._json_bytes = raw
            self._scope = scope
            self._built_ts = time.monotonic() if self._generation == start_gen else 0.0
            self._building = False
            self._cond.notify_all()
            return data, raw

    def get_dict(
        self,
        remote_api: RemoteApiService | None = None,
        question_editor: QuestionEditorService | None = None,
    ) -> dict:
        data, _ = self._get(remote_api=remote_api, question_editor=question_editor)
        return data

    def get_json_bytes(
        self,
        remote_api: RemoteApiService | None = None,
        question_editor: QuestionEditorService | None = None,
    ) -> bytes:
        _, raw = self._get(remote_api=remote_api, question_editor=question_editor)
        return raw


OVERVIEW_CACHE = OverviewCache(ttl_sec=float(os.environ.get("VQA_OVERVIEW_CACHE_TTL", "3.0")))


def invalidate_overview_cache() -> None:
    OVERVIEW_CACHE.invalidate()


def build_video_detail(
    vid: str,
    remote_api: RemoteApiService | None = None,
    question_editor: QuestionEditorService | None = None,
) -> dict | None:
    ov = OVERVIEW_CACHE.get_dict(remote_api=remote_api, question_editor=question_editor)
    summary = next((v for v in ov["videos"] if v["video_id"] == vid), None)
    if not summary:
        return None

    runs_detail = []
    if DELIVERY_RUNS_DIR.is_dir():
        for rdir in sorted(DELIVERY_RUNS_DIR.iterdir(), reverse=True):
            if not rdir.is_dir():
                continue
            r_vid, _ = parse_run_dir_identity(rdir)
            if r_vid != vid:
                continue
            work = rdir / "work"
            reports = rdir / "reports"
            if not work.is_dir() and not reports.is_dir():
                continue
            reports = rdir / "reports"
            inv = read_json_safe(work / "inventory.json") or {}

            # Load queue items keyed by path suffix
            queue_by_path: dict[str, dict] = {}
            q_ordered: list[dict] = []
            qfile = work / "queue.jsonl"
            if qfile.is_file():
                for line in qfile.read_text(encoding="utf-8", errors="replace").splitlines():
                    if not line.strip():
                        continue
                    try:
                        obj = json.loads(line)
                        queue_by_path[obj.get("path", "")] = obj
                        q_ordered.append(obj)
                    except Exception:
                        pass

            decisions, merged = load_decisions_for_run(work)
            dec_by_path: dict[str, dict] = {}
            for d in decisions:
                k = d.get("key", "")
                p = k.split(":", 1)[1] if ":" in k else k
                dec_by_path[p] = d

            # Build readable item list with resolved thumbnail URLs
            items = []
            for q in q_ordered:
                path = q.get("path", "")
                dec = dec_by_path.get(path)
                ev_list = []
                if dec:
                    for ev in dec.get("evidence", []):
                        loc = str(ev.get("locator") or "")
                        thumbs = []
                        # Find any jpg/png filenames mentioned in locator
                        for cand in re.findall(r"[A-Za-z0-9_./\-]+\.(?:jpg|jpeg|png)", loc, re.I):
                            # Resolve relative to work dir or evidence subdirs
                            rel = cand.lstrip("/")
                            if rel.startswith("work/"):
                                rel = rel[len("work/"):]
                            p_direct = work / rel
                            if p_direct.is_file():
                                thumbs.append(f"/api/media/{rdir.name}/{rel}")
                            else:
                                # Search by basename under work/
                                base = Path(rel).name
                                found = next(work.rglob(base), None)
                                if found and found.is_file():
                                    thumbs.append(f"/api/media/{rdir.name}/{found.relative_to(work).as_posix()}")
                        ev_list.append({
                            "kind": ev.get("kind", ""),
                            "start_sec": ev.get("start_sec"),
                            "end_sec": ev.get("end_sec"),
                            "locator": loc,
                            "observation": ev.get("observation", ""),
                            "thumbs": list(dict.fromkeys(thumbs))[:4],
                        })

                items.append({
                    "path": path,
                    "question_id": q.get("question_id", ""),
                    "instance_id": q.get("instance_id", ""),
                    "query_time_sec": q.get("query_time_sec"),
                    "prompt": q.get("prompt", ""),
                    "subcategory": (q.get("context") or {}).get("question_subcategory", ""),
                    "status": (dec or {}).get("status", "pending"),
                    "finding": (dec or {}).get("finding", ""),
                    "rework": (dec or {}).get("rework", ""),
                    "evidence": ev_list,
                })

            qc_report_md = ""
            if (reports / "qc-report.md").is_file():
                qc_report_md = (reports / "qc-report.md").read_text(encoding="utf-8", errors="replace")

            runs_detail.append({
                "run_id": rdir.name,
                "decisions_merged": merged,
                "submission": inv.get("submission", {}),
                "qc_result": read_json_safe(reports / "qc-result.json"),
                "qc_report_md": qc_report_md,
                "items": items,
            })

    return {
        "summary": summary,
        "drive_folder_link": ov["drive"].get("folder_link", DEFAULT_FOLDER_LINK),
        "runs": runs_detail,
    }


class AcceleratedHTTPServer(ThreadingHTTPServer):
    """ThreadingHTTPServer with higher backlog and TCP_NODELAY for high-throughput parallel uploads."""

    request_queue_size = 128
    daemon_threads = True

    def get_request(self):
        sock, addr = super().get_request()
        try:
            sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
        except OSError:
            pass
        return sock, addr


class DashboardHandler(BaseHTTPRequestHandler):
    server_version = "VQADashboard/2.2"
    protocol_version = "HTTP/1.1"
    timeout = 180

    def _client_ip(self) -> str:
        hdrs = getattr(self, "headers", None)
        if hdrs is not None:
            real_ip = (hdrs.get("X-Real-IP") or "").strip()
            if real_ip:
                return real_ip
            xff = (hdrs.get("X-Forwarded-For") or "").strip()
            if xff:
                return xff.split(",")[0].strip()
        return self.address_string()

    def log_message(self, fmt: str, *args) -> None:
        sys.stderr.write(f"[{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}] {self._client_ip()} {fmt % args}\n")

    def _remote_api(self) -> RemoteApiService:
        api = getattr(self.server, "remote_api", None)
        if api is None:
            raise ApiError("remote api service not initialized", status=500)
        return api

    def _general_store(self) -> GeneralFileUploadStore:
        store = getattr(self.server, "general_uploads", None)
        if store is None:
            raise ApiError("general upload store not initialized", status=500)
        return store

    def _delivery_dirs(self) -> tuple[Path, Path, Path]:
        d_dir = getattr(self.server, "deliveries_dir", DELIVERIES_DIR)
        r_dir = getattr(self.server, "receipts_dir", RECEIPTS_DIR)
        p_root = getattr(self.server, "project_root", PROJECT_ROOT)
        return Path(d_dir), Path(r_dir), Path(p_root)

    def _question_editor(self) -> QuestionEditorService:
        qe = getattr(self.server, "question_editor", None)
        if qe is None:
            d_dir, r_dir, p_root = self._delivery_dirs()
            wf_dir = getattr(getattr(self.server, "remote_api", None), "workflow_dir", WORKFLOW_DIR)
            dr_dir = getattr(self.server, "delivery_runs_dir", p_root / "delivery_runs")
            st_path = getattr(self.server, "recheck_state_path", PI_RECHECK_STATE_FILE)
            log_dir = getattr(self.server, "log_dir", DASHBOARD_DIR / "logs")
            qe = QuestionEditorService(
                project_root=p_root,
                workflow_dir=Path(wf_dir),
                deliveries_dir=d_dir,
                receipts_dir=r_dir,
                delivery_runs_dir=Path(dr_dir),
                state_path=Path(st_path),
                log_dir=Path(log_dir),
            )
            self.server.question_editor = qe  # type: ignore[attr-defined]
        return qe

    def _pi_delivery_store(self) -> PiDeliveryUploadStore:
        store = getattr(self.server, "pi_delivery_uploads", None)
        if store is None:
            d_dir, r_dir, _ = self._delivery_dirs()
            qe = self._question_editor()
            store = PiDeliveryUploadStore(
                d_dir,
                r_dir,
                on_registered=qe.clear_recheck_state,
            )
            self.server.pi_delivery_uploads = store  # type: ignore[attr-defined]
        return store

    def _resolve_delivery_zip(self, vid: str) -> Path:
        d_dir, r_dir, _ = self._delivery_dirs()
        zp = find_delivery_zip(vid, d_dir, r_dir)
        if zp is None or not zp.is_file():
            raise ApiError(f"未找到视频 {vid} 对应的本地 pi 交付包 ZIP", status=404)
        return zp

    def _expected_token(self) -> str:
        return getattr(self.server, "auth_token", "")

    def _extract_token(self, query: dict[str, list[str]]) -> tuple[str, bool]:
        """Return (token, from_query)."""
        if "token" in query and query["token"]:
            return query["token"][0].strip(), True
        hdr = (self.headers.get("X-Upload-Token") or "").strip()
        if hdr:
            return hdr, False
        auth = (self.headers.get("Authorization") or "").strip()
        if auth.lower().startswith("bearer "):
            return auth[7:].strip(), False
        raw_cookie = self.headers.get("Cookie", "")
        if raw_cookie:
            c = cookies.SimpleCookie()
            try:
                c.load(raw_cookie)
                if "vqa_dash_token" in c:
                    return c["vqa_dash_token"].value.strip(), False
            except Exception:
                pass
        return "", False

    def _is_authorized(self, query: dict[str, list[str]]) -> tuple[bool, bool]:
        expected = self._expected_token()
        if not expected:
            return True, False
        got, from_query = self._extract_token(query)
        return secrets.compare_digest(got, expected), from_query

    def _read_json_body(self, max_bytes: int = 65536) -> dict:
        raw_len = self.headers.get("Content-Length")
        if not raw_len:
            return {}
        try:
            length = int(raw_len)
        except ValueError as exc:
            raise ApiError("Content-Length 无效", status=400) from exc
        if length <= 0:
            return {}
        if length > max_bytes:
            raise ApiError("JSON 请求体过大", status=413)
        body = self.rfile.read(length)
        if not body.strip():
            return {}
        try:
            parsed = json.loads(body.decode("utf-8"))
        except Exception as exc:
            raise ApiError(f"JSON 解析失败: {exc}", status=400) from exc
        if not isinstance(parsed, dict):
            raise ApiError("JSON 请求体必须是对象", status=400)
        return parsed

    def _send_json_bytes(self, body: bytes, status: int = 200, set_cookie: str | None = None) -> None:
        force_close = bool(status >= 400 and getattr(self, "command", "") in ("PUT", "POST"))
        if force_close:
            self.close_connection = True
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        if force_close:
            self.send_header("Connection", "close")
        else:
            self.send_header("Keep-Alive", "timeout=180, max=500")
        if set_cookie:
            self.send_header("Set-Cookie", f"vqa_dash_token={set_cookie}; Path=/; HttpOnly; SameSite=Lax")
        self.end_headers()
        try:
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            self.close_connection = True

    def _send_json(self, payload: dict, status: int = 200, set_cookie: str | None = None) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self._send_json_bytes(body, status=status, set_cookie=set_cookie)

    def _send_api_error(self, exc: ApiError) -> None:
        payload = {"ok": False, "error": exc.message}
        if exc.extra:
            payload.update(exc.extra)
        self._send_json(payload, status=exc.status)

    def _send_file_stream(
        self,
        file_path: Path,
        *,
        content_type: str = "application/zip",
        download_name: str | None = None,
        extra_headers: dict[str, str] | None = None,
        head_only: bool = False,
    ) -> None:
        size = file_path.stat().st_size
        name = download_name or file_path.name
        ascii_name = re.sub(r"[^A-Za-z0-9._-]", "_", name)
        self.send_response(200)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(size))
        self.send_header("Cache-Control", "no-store")
        self.send_header(
            "Content-Disposition",
            f"attachment; filename=\"{ascii_name}\"; filename*=UTF-8''{quote(name)}",
        )
        for k, v in (extra_headers or {}).items():
            if v is not None and v != "":
                self.send_header(k, str(v))
        self.end_headers()
        if head_only:
            return
        with file_path.open("rb") as fh:
            try:
                while True:
                    buf = fh.read(1024 * 1024)
                    if not buf:
                        break
                    self.wfile.write(buf)
            except (BrokenPipeError, ConnectionResetError):
                self.close_connection = True

    def _send_html(self, html: str, status: int = 200, set_cookie: str | None = None) -> None:
        body = html.encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        if set_cookie:
            self.send_header("Set-Cookie", f"vqa_dash_token={set_cookie}; Path=/; HttpOnly; SameSite=Lax")
        self.end_headers()
        try:
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            self.close_connection = True

    def _send_login_page(self) -> None:
        self._send_html(
            """<!doctype html><html lang="zh-CN"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>VQA 质检与交付看板 · 访问验证</title>
<style>body{font-family:-apple-system,BlinkMacSystemFont,"Segoe UI","PingFang SC","Microsoft YaHei",sans-serif;background:#f4f6fb;margin:0;display:flex;align-items:center;justify-content:center;min-height:100vh;color:#1e293b}
.card{background:#fff;border-radius:16px;padding:32px;width:min(420px,92vw);box-shadow:0 12px 32px rgba(15,23,42,.08);border:1px solid #e2e8f0}
h1{font-size:20px;margin:0 0 8px}p{color:#64748b;font-size:14px;margin:0 0 20px}
input{width:100%;box-sizing:border-box;padding:12px 14px;border:1px solid #cbd5e1;border-radius:10px;font-size:14px;margin-bottom:14px}
button{width:100%;padding:12px;border:0;border-radius:10px;background:#2563eb;color:#fff;font-size:15px;font-weight:600;cursor:pointer}
button:hover{background:#1d4ed8}</style></head><body>
<form class="card" method="GET" action="/">
<h1>🔒 VQA 质检与交付看板</h1>
<p>请输入访问令牌（与原上传页 token 相同）即可进入看板。</p>
<input type="password" name="token" placeholder="粘贴访问 token" required autofocus>
<button type="submit">进入看板</button>
</form></body></html>""",
            status=401,
        )

    def _handle_result_zip(self, identifier: str, *, head_only: bool) -> None:
        try:
            zip_path, detail = self._remote_api().locate_result_zip(identifier)
            outcome_status = ""
            if isinstance(detail.get("result_outcome"), dict):
                outcome_status = str(detail["result_outcome"].get("status") or "")
            self._send_file_stream(
                zip_path,
                download_name=zip_path.name,
                extra_headers={
                    "X-File-SHA256": detail.get("result_sha256") or "",
                    "X-Job-Id": detail.get("workflow_job_id") or detail["job_id"],
                    "X-Job-Status": detail["status"],
                    "X-Result-Status": outcome_status,
                },
                head_only=head_only,
            )
        except ApiError as exc:
            if head_only:
                self.send_response(exc.status)
                self.send_header("Content-Length", "0")
                self.end_headers()
            else:
                self._send_api_error(exc)

    def do_HEAD(self) -> None:
        parsed = urlsplit(self.path)
        path = parsed.path
        query = parse_qs(parsed.query)

        if path == "/health":
            self.send_response(200)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", "0")
            self.end_headers()
            return

        authed, _ = self._is_authorized(query)
        if not authed:
            self.send_response(401)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return

        if path.startswith("/api/job/") and path.endswith("/result.zip"):
            ident = unquote(path[len("/api/job/"):-len("/result.zip")]).strip("/")
            self._handle_result_zip(ident, head_only=True)
            return

        self.send_response(404)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def do_GET(self) -> None:
        parsed = urlsplit(self.path)
        path = parsed.path
        query = parse_qs(parsed.query)

        if path == "/health":
            api = getattr(self.server, "remote_api", None)
            worker_status = api.get_worker_status() if api is not None else None
            payload = {
                "status": "ok",
                "port": self.server.server_port,
                "remote_api": True,
                "dispatcher_mode": worker_status["mode"] if worker_status else "external",
                "worker_running": bool(worker_status["running"]) if worker_status else False,
                "worker": worker_status,
                "max_upload_bytes": MAX_UPLOAD_BYTES,
                "max_chunk_bytes": MAX_CHUNK_BYTES,
                "parallel_upload": True,
                "http_keepalive": True,
            }
            self._send_json(payload)
            return

        if path.startswith("/static/"):
            rel = unquote(path[len("/static/"):]).lstrip("/")
            if not rel or ".." in rel or "\\" in rel:
                self.send_error(403)
                return
            static_root = (DASHBOARD_DIR / "static").resolve()
            target = (static_root / rel).resolve()
            if not str(target).startswith(str(static_root) + os.sep) or not target.is_file():
                self.send_error(404)
                return
            ext = target.suffix.lower()
            mime_map = {
                ".js": "application/javascript; charset=utf-8",
                ".mjs": "application/javascript; charset=utf-8",
                ".css": "text/css; charset=utf-8",
                ".json": "application/json; charset=utf-8",
                ".svg": "image/svg+xml",
                ".png": "image/png",
                ".ico": "image/x-icon",
            }
            if ext not in mime_map:
                self.send_error(403)
                return
            data = target.read_bytes()
            cache_hdr = "public, max-age=86400" if rel.startswith("vendor/") else "no-cache"
            self.send_response(200)
            self.send_header("Content-Type", mime_map[ext])
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", cache_hdr)
            self.end_headers()
            self.wfile.write(data)
            return

        authed, from_query = self._is_authorized(query)
        if not authed:
            if path.startswith("/api/"):
                self._send_json({"error": "unauthorized"}, status=401)
            else:
                self._send_login_page()
            return

        cookie_val = self._expected_token() if from_query else None

        if path in ("/", "/index.html"):
            index_path = DASHBOARD_DIR / "index.html"
            self._send_html(index_path.read_text(encoding="utf-8"), set_cookie=cookie_val)
            return

        if path == "/api/overview":
            self._send_json_bytes(
                OVERVIEW_CACHE.get_json_bytes(
                    getattr(self.server, "remote_api", None),
                    getattr(self.server, "question_editor", None),
                ),
                set_cookie=cookie_val,
            )
            return

        if path == "/api/eval-config":
            try:
                self._send_json(self._remote_api().get_eval_config(), set_cookie=cookie_val)
            except ApiError as exc:
                self._send_api_error(exc)
            return

        if path == "/api/files/list":
            try:
                self._send_json(self._general_store().list_files())
            except ApiError as exc:
                self._send_api_error(exc)
            return

        if path.startswith("/api/files/download/"):
            fname = unquote(path[len("/api/files/download/"):])
            try:
                fpath = self._general_store().resolve_download(fname)
                ctype = mimetypes.guess_type(str(fpath))[0] or "application/octet-stream"
                self._send_file_stream(fpath, content_type=ctype, download_name=fpath.name)
            except ApiError as exc:
                self._send_api_error(exc)
            return

        if path.startswith("/api/files/upload/status/"):
            upload_id = unquote(path[len("/api/files/upload/status/"):]).strip("/")
            try:
                self._send_json(self._general_store().get_upload_status(upload_id))
            except ApiError as exc:
                self._send_api_error(exc)
            return

        if path.startswith("/api/delivery/upload/status/"):
            upload_id = unquote(path[len("/api/delivery/upload/status/"):]).strip("/")
            try:
                self._send_json(self._pi_delivery_store().get_upload_status(upload_id))
            except ApiError as exc:
                self._send_api_error(exc)
            return

        if path.startswith("/api/upload/status/"):
            upload_id = unquote(path[len("/api/upload/status/"):]).strip("/")
            try:
                self._send_json(self._remote_api().get_upload_status(upload_id))
            except ApiError as exc:
                self._send_api_error(exc)
            return

        if path == "/api/jobs":
            try:
                limit = int((query.get("limit") or ["200"])[0])
            except ValueError:
                self._send_json({"ok": False, "error": "limit 必须为整数"}, status=400)
                return
            try:
                data = self._remote_api().list_jobs(
                    batch_tag=(query.get("batch_tag") or [None])[0],
                    status=(query.get("status") or [None])[0],
                    video_id=(query.get("video_id") or [None])[0],
                    sha256=(query.get("sha256") or [None])[0],
                    limit=limit,
                )
                self._send_json(data)
            except ApiError as exc:
                self._send_api_error(exc)
            return

        if path.startswith("/api/job/") and path.endswith("/result.zip"):
            ident = unquote(path[len("/api/job/"):-len("/result.zip")]).strip("/")
            self._handle_result_zip(ident, head_only=False)
            return

        if path.startswith("/api/job/"):
            ident = unquote(path[len("/api/job/"):]).strip("/")
            if "/" in ident:
                self.send_error(404)
                return
            try:
                detail = self._remote_api().get_job_detail(ident)
                self._send_json({"ok": True, **detail})
            except ApiError as exc:
                self._send_api_error(exc)
            return

        if path.startswith("/api/delivery/") and path.endswith("/trajectory"):
            vid = unquote(path[len("/api/delivery/"):-len("/trajectory")]).strip("/")
            model = (query.get("model") or [""])[0].strip()
            rnd = (query.get("round") or [""])[0].strip()
            qid = (query.get("qid") or [""])[0].strip()
            if not model or not rnd or not qid:
                self._send_json({"ok": False, "error": "缺少 model / round / qid 参数"}, status=400)
                return
            try:
                zp = self._resolve_delivery_zip(vid)
                data = load_trajectory_detail(zp, model, rnd, qid)
                self._send_json(data)
            except ApiError as exc:
                self._send_api_error(exc)
            return

        if path.startswith("/api/delivery/"):
            vid = unquote(path[len("/api/delivery/"):]).strip("/")
            if "/" in vid:
                self.send_error(404)
                return
            try:
                zp = self._resolve_delivery_zip(vid)
                data = load_delivery_review(zp)
                drive_snap = DRIVE_CACHE.snapshot()
                df, df_kind = match_drive_file_with_kind(
                    vid, data["meta"].get("video_title", ""), {"output_name": zp.name}, drive_snap.get("files", [])
                )
                data["drive"] = {
                    "uploaded": df is not None,
                    "match_kind": df_kind,
                    "file": df,
                    "folder_link": drive_snap.get("folder_link", DEFAULT_FOLDER_LINK),
                }
                self._send_json(data)
            except ApiError as exc:
                self._send_api_error(exc)
            return

        if path.startswith("/api/video/") and path.endswith("/questions"):
            vid = unquote(path[len("/api/video/"):-len("/questions")]).strip("/")
            inbox_fn = (query.get("inbox_filename") or [None])[0]
            try:
                data = self._question_editor().load_questions(vid, inbox_filename=inbox_fn)
                self._send_json(data)
            except ApiError as exc:
                self._send_api_error(exc)
            return

        if path.startswith("/api/video/"):
            vid = unquote(path[len("/api/video/"):]).strip("/")
            detail = build_video_detail(
                vid,
                remote_api=getattr(self.server, "remote_api", None),
                question_editor=getattr(self.server, "question_editor", None),
            )
            if not detail:
                self._send_json({"error": "video not found"}, status=404)
                return
            self._send_json(detail)
            return

        if path.startswith("/api/media/"):
            rest = unquote(path[len("/api/media/"):])
            parts = rest.split("/", 1)
            if len(parts) != 2:
                self.send_error(404)
                return
            run_id, rel = parts
            if "/" in run_id or ".." in run_id:
                self.send_error(403)
                return
            work_root = (DELIVERY_RUNS_DIR / run_id / "work").resolve()
            target = (work_root / rel).resolve()
            if not str(target).startswith(str(work_root) + os.sep) or not target.is_file():
                self.send_error(404)
                return
            if target.suffix.lower() not in (".jpg", ".jpeg", ".png", ".webp"):
                self.send_error(403)
                return
            data = target.read_bytes()
            ctype = mimetypes.guess_type(str(target))[0] or "image/jpeg"
            self.send_response(200)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "public, max-age=300")
            self.end_headers()
            self.wfile.write(data)
            return

        self.send_error(404)

    def _handle_chunk_upload(self, path: str, query: dict[str, list[str]]) -> bool:
        """Handle chunked binary uploads via PUT or POST (for proxy/firewall compatibility)."""
        if path.startswith("/api/delivery/upload/chunk/"):
            upload_id = unquote(path[len("/api/delivery/upload/chunk/"):]).strip("/")
            store = self._pi_delivery_store()
        elif path.startswith("/api/files/upload/chunk/"):
            upload_id = unquote(path[len("/api/files/upload/chunk/"):]).strip("/")
            store = self._general_store()
        elif path.startswith("/api/upload/chunk/"):
            upload_id = unquote(path[len("/api/upload/chunk/"):]).strip("/")
            store = self._remote_api()
        else:
            return False

        try:
            self.connection.settimeout(180)
        except OSError:
            pass

        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            self._send_json({"ok": False, "error": "Content-Length 无效"}, status=400)
            return True

        try:
            sess, _ = store._get_session(upload_id)
            offset = parse_chunk_offset(query, self.headers, length, sess["size"])
            res = store.write_chunk(upload_id, self.rfile, length, offset=offset)
            self._send_json(res)
        except ApiError as exc:
            self._send_api_error(exc)
        return True

    def _collect_video_trash_artifacts(self, vid: str) -> dict[str, Any]:
        """Collect all local files/directories associated with a video_id for safe soft-delete."""
        d_dir, r_dir, p_root = self._delivery_dirs()
        remote_api = getattr(self.server, "remote_api", None)
        wf_dir = Path(getattr(remote_api, "workflow_dir", WORKFLOW_DIR)).resolve()
        dr_dir = Path(getattr(self.server, "delivery_runs_dir", p_root / "delivery_runs")).resolve()
        inbox_dir = wf_dir / "inbox"
        jobs_dir = wf_dir / "jobs"
        results_dir = wf_dir / "results"

        tmap = load_task_video_id_map(remote_api)
        items: list[tuple[str, Path]] = []
        job_ids: set[str] = set()
        inbox_filenames: set[str] = set()
        title = ""

        # 1) inbox/*.zip matching canonical vid
        if inbox_dir.is_dir():
            for z in sorted(inbox_dir.glob("*.zip")):
                zvid, zmeta = resolve_inbox_video_id(z, tmap)
                if zvid == vid:
                    items.append(("inbox", z))
                    inbox_filenames.add(z.name)
                    if not title and zmeta.get("video_title"):
                        title = str(zmeta["video_title"])

        # 2) jobs/2026* directories matching vid
        if jobs_dir.is_dir():
            for jdir in sorted(jobs_dir.glob("2026*")):
                if not jdir.is_dir():
                    continue
                j = read_json_safe(jdir / "job.json")
                if not isinstance(j, dict):
                    continue
                fname = str(j.get("input_filename") or "")
                card_vid = ""
                review_rel = j.get("review_folder")
                q_cands = ([jdir / review_rel / "questions.json"] if review_rel else []) + [
                    jdir / "received/review/questions.json"
                ]
                jtitle = ""
                for qjson in q_cands:
                    if qjson.is_file():
                        qdoc = read_json_safe(qjson)
                        if isinstance(qdoc, dict):
                            jtitle = str(qdoc.get("video_title") or "")
                            if qdoc.get("video_id"):
                                card_vid = str(qdoc["video_id"])
                        break
                outcome_vid = str((j.get("result_outcome") or {}).get("video_id") or "")
                jvid = None
                if fname and fname in tmap:
                    jvid = tmap[fname]
                elif fname and REVIEWER_NUM_RE.match(Path(fname).stem):
                    jvid = REVIEWER_NUM_RE.match(Path(fname).stem).group(1)  # type: ignore[union-attr]
                elif outcome_vid or card_vid:
                    jvid = outcome_vid or card_vid
                else:
                    jvid = extract_video_id(fname) or jdir.name
                if jvid == vid:
                    items.append(("job", jdir))
                    job_ids.add(jdir.name)
                    if fname:
                        inbox_filenames.add(fname)
                    if not title and jtitle:
                        title = jtitle

        # 3) results/*.zip matching vid or matched job_ids
        if results_dir.is_dir():
            for zp in sorted(results_dir.glob("*.zip")):
                rvid = None
                m_jid = JOB_ID_IN_NAME_RE.search(zp.name)
                if m_jid and m_jid.group(1) in job_ids:
                    rvid = vid
                if not rvid:
                    try:
                        with zipfile.ZipFile(zp, "r") as zf:
                            if "evaluation.json" in zf.namelist():
                                ev = json.loads(zf.read("evaluation.json").decode("utf-8"))
                                if ev.get("video_id"):
                                    rvid = str(ev["video_id"])
                    except Exception:
                        pass
                if not rvid:
                    rvid = extract_video_id(zp.name)
                if rvid == vid:
                    items.append(("result", zp))

        # 4) delivery_runs/* matching vid
        if dr_dir.is_dir():
            for rdir in sorted(dr_dir.iterdir()):
                if not rdir.is_dir():
                    continue
                m = RUN_VID_RE.match(rdir.name)
                rvid = m.group(1) if m else None
                inv = read_json_safe(rdir / "work" / "inventory.json") or {}
                if not rvid:
                    qfile = rdir / "work" / "queue.jsonl"
                    if qfile.is_file():
                        first = qfile.read_text(encoding="utf-8", errors="replace").splitlines()[:1]
                        if first:
                            try:
                                rvid = str(json.loads(first[0]).get("video_id") or "")
                            except Exception:
                                pass
                if not rvid:
                    sub = inv.get("submission") or {}
                    if sub.get("video_id"):
                        rvid = str(sub["video_id"])
                if rvid == vid:
                    items.append(("delivery_run", rdir))
                    if not title:
                        sub = inv.get("submission") or {}
                        title = str(sub.get("video_title") or "")

        # 5) delivery_receipts/* & deliveries/*.zip matching vid
        matched_delivery_names: set[str] = set()
        if r_dir.is_dir():
            for p in sorted(r_dir.glob("*.json")):
                data = read_json_safe(p)
                if isinstance(data, dict) and str(data.get("video_id") or "").strip() == vid:
                    items.append(("receipt", p))
                    if not title and data.get("video_title"):
                        title = str(data["video_title"])
                    if data.get("output"):
                        out_p = Path(str(data["output"]))
                        matched_delivery_names.add(out_p.name)
                        if out_p.is_file():
                            items.append(("delivery_zip", out_p))
                        elif (d_dir / out_p.name).is_file():
                            items.append(("delivery_zip", d_dir / out_p.name))
            # Optional bilingual reason CSV companion
            csv_cand = r_dir / f"{re.sub(r'[^A-Za-z0-9._-]', '_', vid)}_reason_bilingual.csv"
            if csv_cand.is_file():
                items.append(("receipt", csv_cand))

        if d_dir.is_dir():
            for zp in sorted(d_dir.glob("*.zip")):
                if zp.name in matched_delivery_names:
                    items.append(("delivery_zip", zp))
                    continue
                meta = read_zip_card_meta_cached(zp)
                zvid = meta.get("video_id") or extract_video_id(zp.name)
                if zvid == vid:
                    items.append(("delivery_zip", zp))
                    if not title and meta.get("video_title"):
                        title = str(meta["video_title"])

        return {
            "project_root": p_root,
            "workflow_dir": wf_dir,
            "trash_root": p_root / ".trash",
            "items": items,
            "job_ids": job_ids,
            "inbox_filenames": inbox_filenames,
            "title": title or f"视频 {vid}",
        }

    def _retry_single_video(
        self,
        vid: str,
        *,
        models: Any = None,
        batch_tag: str | None = None,
        overview_dict: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        api = self._remote_api()
        qe = getattr(self.server, "question_editor", None)
        ov = overview_dict if overview_dict is not None else build_overview(remote_api=api, question_editor=qe)
        v = next((item for item in ov.get("videos") or [] if str(item.get("video_id")) == str(vid)), None)

        # Fallback: check DB tasks & api.jobs_dir directly (supports isolated test workspaces)
        wf_id = ""
        job_info = (v or {}).get("gemini_job")
        retry_info = (v or {}).get("retry_info")
        task_info = (v or {}).get("task_info")
        inbox_info = (v or {}).get("inbox")

        if job_info and job_info.get("job_id"):
            wf_id = str(job_info["job_id"])
        elif task_info and task_info.get("task_id"):
            t_full = api.store.get_task(int(str(task_info["task_id"]).removeprefix("task_")))
            if t_full and t_full.get("workflow_job_id"):
                wf_id = str(t_full["workflow_job_id"])

        # Fallback: if overview lacked job_info (e.g., isolated test api.jobs_dir), inspect api.jobs_dir directly
        if (job_info is None) and wf_id and (api.jobs_dir / wf_id / "job.json").is_file():
            jraw = read_json_safe(api.jobs_dir / wf_id / "job.json") or {}
            rdir_name = str(jraw.get("run_directory") or "run")
            has_plan = (api.jobs_dir / wf_id / rdir_name / "run.json").is_file()
            jstate = str(jraw.get("state") or "")
            tstat = str((task_info or {}).get("status") or "")
            already_act = tstat in ("queued", "running")
            retry_info = {
                "can_retry": (not already_act) and jstate not in ("result_pass", "ready"),
                "already_active": already_act,
                "is_normal_difficulty_fail": False,
                "mode": "resume_retry" if has_plan else "reprepare_resume",
                "workflow_job_id": wf_id,
                "all_invoked_models": jraw.get("invoked_models") or jraw.get("execution_models") or (task_info or {}).get("eval_models") or [],
            }

        if v is None:
            matched_tasks = api.store.find_matching_tasks(video_id=vid)
            if not matched_tasks:
                raise ApiError(f"未找到视频 #{vid} 的评测记录", status=404)
            latest_t = matched_tasks[-1]
            wf_id = str(latest_t.get("workflow_job_id") or "")
            task_info = latest_t
            if latest_t.get("status") in ("queued", "running"):
                return {
                    "ok": True,
                    "video_id": vid,
                    "already_active": True,
                    "status": latest_t["status"],
                    "task_id": latest_t.get("task_id"),
                    "message": f"#{vid} 已在 {latest_t['status']} 状态，无需重复入队",
                }
            # Inspect job dir inside api.jobs_dir if present
            has_plan = False
            if wf_id and (api.jobs_dir / wf_id / "job.json").is_file():
                jraw = read_json_safe(api.jobs_dir / wf_id / "job.json") or {}
                rdir_name = str(jraw.get("run_directory") or "run")
                has_plan = (api.jobs_dir / wf_id / rdir_name / "run.json").is_file()
                mode = "resume_retry" if has_plan else "reprepare_resume"
            else:
                mode = "fresh_start"
            retry_info = {
                "can_retry": True,
                "already_active": False,
                "is_normal_difficulty_fail": False,
                "mode": mode,
                "workflow_job_id": wf_id,
                "all_invoked_models": latest_t.get("eval_models") or [],
            }

        assert retry_info is not None
        if retry_info.get("already_active"):
            return {
                "ok": True,
                "video_id": vid,
                "already_active": True,
                "status": (task_info or {}).get("status") or "running",
                "task_id": (task_info or {}).get("task_id"),
                "message": f"#{vid} 当前正在运行或已排队中，无需重复入队",
            }
        if retry_info.get("is_normal_difficulty_fail"):
            raise ApiError(
                f"#{vid} 为正常难度未达标（模型全对，无技术报错），无需补跑失败题",
                status=409,
                extra={"video_id": vid, "is_normal_difficulty_fail": True},
            )
        if not retry_info.get("can_retry") or not retry_info.get("mode"):
            raise ApiError(
                f"#{vid} 当前没有可补跑的失败或未完成项",
                status=409,
                extra={"video_id": vid},
            )

        mode = str(retry_info["mode"])
        wf_id = str(retry_info.get("workflow_job_id") or wf_id or "")
        cfg = api.get_eval_config()

        if mode == "resume_retry":
            if not wf_id:
                raise ApiError(f"#{vid} 缺少 workflow_job_id，无法续跑", status=409)
            req_models = models if models is not None else (
                (job_info or {}).get("invoked_models")
                or (job_info or {}).get("execution_models")
                or retry_info.get("all_invoked_models")
                or None
            )
            eff_rounds = int((job_info or {}).get("target_rounds") or cfg.get("rounds") or 2)
            res = api.resume_job(
                wf_id,
                retry_failures=True,
                batch_tag=batch_tag or (task_info or {}).get("batch_tag"),
                models=req_models,
                rounds=eff_rounds,
            )
            return {
                "ok": True,
                "video_id": vid,
                "mode": mode,
                "already_active": bool(res.get("already_active")),
                "already_finished": bool(res.get("already_finished")),
                "task_id": res.get("task_id"),
                "job_id": res.get("job_id") or wf_id,
                "status": res.get("status") or "queued",
                "queue_position": res.get("queue_position", 0),
                "models": req_models,
                "message": (
                    f"#{vid} 已入队补跑失败题（保留已成功记录）"
                    if not res.get("already_active")
                    else f"#{vid} 已在运行或排队中"
                ),
            }

        if mode == "reprepare_resume":
            if not wf_id:
                raise ApiError(f"#{vid} 缺少 workflow_job_id，无法重新准备", status=409)
            jdir = api.jobs_dir / wf_id
            jfile = jdir / "job.json"
            if not jfile.is_file():
                raise ApiError(f"#{vid} 任务目录缺失: {wf_id}", status=404)
            jdata = read_json_safe(jfile) or {}
            rdir_name = str(jdata.get("run_directory") or "run")
            rdir = jdir / rdir_name
            archived_name = ""
            if rdir.is_dir() and not (rdir / "run.json").is_file():
                stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
                archived = jdir / f"{rdir_name}.partial_retry_{stamp}"
                idx = 1
                while archived.exists():
                    idx += 1
                    archived = jdir / f"{rdir_name}.partial_retry_{stamp}_{idx}"
                shutil.move(str(rdir), str(archived))
                archived_name = archived.name
            eff_models = models if models is not None else cfg["models"]
            eff_rounds = int(cfg.get("rounds") or 2)
            eff_gfps = normalize_gemini_fps(cfg.get("gemini_fps")) or 0.25
            jdata["state"] = "received"
            jdata["error"] = None
            jdata["gemini_fps"] = eff_gfps
            jdata["gemini_fps_policy"] = "auto" if eff_gfps == "auto" else "fixed"
            atomic_write_json(jfile, jdata)
            res = api.resume_job(
                wf_id,
                retry_failures=True,
                batch_tag=batch_tag or (task_info or {}).get("batch_tag"),
                models=eff_models,
                rounds=eff_rounds,
                gemini_fps=eff_gfps,
            )
            return {
                "ok": True,
                "video_id": vid,
                "mode": mode,
                "archived_partial_run": archived_name,
                "task_id": res.get("task_id"),
                "job_id": res.get("job_id") or wf_id,
                "status": res.get("status") or "queued",
                "queue_position": res.get("queue_position", 0),
                "models": eff_models,
                "message": f"#{vid} 已无损归档残缺预处理目录并重新排队（gemini_fps={format_gemini_fps_arg(eff_gfps)}）",
            }

        # mode == "fresh_start"
        fname = (inbox_info or {}).get("filename") or (task_info or {}).get("saved_filename") or ""
        target_path = (api.inbox_dir / fname) if fname else None
        if not target_path or not target_path.is_file():
            raise ApiError(f"#{vid} 未在收件箱找到原 ZIP 文件（{fname or '未知'}），无法重跑", status=404)
        eff_models = models if models is not None else cfg["models"]
        eff_rounds = int(cfg.get("rounds") or 2)
        eff_gfps = normalize_gemini_fps(cfg.get("gemini_fps")) or 0.25
        from dashboard.remote_api import sha256_file as _sha256_file
        actual_sha = (task_info or {}).get("sha256") or _sha256_file(target_path)
        cli_cmd = build_workflow_cli_preview("start", target_path.name, eff_models, eff_rounds, gemini_fps=eff_gfps)
        task, created = api.store.enqueue_start(
            target=str(target_path),
            sha256=actual_sha,
            video_id=vid,
            original_filename=(task_info or {}).get("original_filename") or target_path.name,
            saved_filename=target_path.name,
            batch_tag=batch_tag or (task_info or {}).get("batch_tag"),
            eval_models=eff_models,
            eval_rounds=eff_rounds,
            eval_gemini_fps=eff_gfps,
            cli_command=cli_cmd,
        )
        if created:
            api.notify_dispatcher()
        return {
            "ok": True,
            "video_id": vid,
            "mode": mode,
            "already_active": not created,
            "task_id": task["task_id"],
            "job_id": task["task_id"],
            "status": task["status"],
            "queue_position": api.store.queue_position(int(task["id"])) if task["status"] == "queued" else 0,
            "models": eff_models,
            "message": f"#{vid} 已重新加入评测队列",
        }

    def _handle_trash_video(self, vid: str, req: dict[str, Any] | None = None) -> None:
        try:
            ctx = self._collect_video_trash_artifacts(vid)
            qe = getattr(self.server, "question_editor", None)
            recheck_state = None
            clear_fn = None
            if qe is not None:
                recheck_state = qe.get_recheck_states().get(vid)
                clear_fn = qe.clear_recheck_state
            res = trash_video_package(
                video_id=vid,
                title=ctx["title"],
                project_root=ctx["project_root"],
                workflow_dir=ctx["workflow_dir"],
                trash_root=ctx["trash_root"],
                items_to_move=ctx["items"],
                job_ids=ctx["job_ids"],
                inbox_filenames=ctx["inbox_filenames"],
                remote_api=getattr(self.server, "remote_api", None),
                recheck_state=recheck_state,
                clear_recheck_fn=clear_fn,
                reason=str((req or {}).get("reason") or ""),
            )
            invalidate_overview_cache()
            self._send_json(res)
        except ApiError as exc:
            self._send_api_error(exc)

    def _handle_trash_general_file(self, filename: str, req: dict[str, Any] | None = None) -> None:
        try:
            store = self._general_store()
            _, _, p_root = self._delivery_dirs()
            res = trash_general_file(
                filename=filename,
                general_uploads_dir=store.target_dir,
                project_root=p_root,
                trash_root=p_root / ".trash",
                reason=str((req or {}).get("reason") or ""),
            )
            self._send_json(res)
        except ApiError as exc:
            self._send_api_error(exc)

    def do_DELETE(self) -> None:
        parsed = urlsplit(self.path)
        path = parsed.path
        query = parse_qs(parsed.query)
        authed, _ = self._is_authorized(query)
        if not authed:
            self._send_json({"error": "unauthorized"}, status=401)
            return

        if path.startswith("/api/video/"):
            vid = unquote(path[len("/api/video/"):]).strip("/")
            if "/" not in vid:
                self._handle_trash_video(vid)
                return

        if path.startswith("/api/files/"):
            fname = unquote(path[len("/api/files/"):]).strip("/")
            if "/" not in fname:
                self._handle_trash_general_file(fname)
                return

        self.send_error(404)

    def do_POST(self) -> None:
        parsed = urlsplit(self.path)
        path = parsed.path
        query = parse_qs(parsed.query)
        authed, _ = self._is_authorized(query)
        if not authed:
            self._send_json({"error": "unauthorized"}, status=401)
            return

        # Allow POST for chunk uploads too (proxy/firewall friendly fallback for PUT)
        if self._handle_chunk_upload(path, query):
            return

        if path.startswith("/api/video/") and path.endswith("/trash"):
            vid = unquote(path[len("/api/video/"):-len("/trash")]).strip("/")
            try:
                req = self._read_json_body()
            except ApiError as exc:
                self._send_api_error(exc)
                return
            self._handle_trash_video(vid, req)
            return

        if path.startswith("/api/files/trash/"):
            fname = unquote(path[len("/api/files/trash/"):])
            try:
                req = self._read_json_body()
            except ApiError as exc:
                self._send_api_error(exc)
                return
            self._handle_trash_general_file(fname, req)
            return

        if path == "/api/eval-config":
            try:
                req = self._read_json_body()
                res = self._remote_api().save_eval_config(
                    models=req.get("models"),
                    rounds=req.get("rounds", 2),
                    gemini_fps=req.get("gemini_fps"),
                )
                invalidate_overview_cache()
                self._send_json(res)
            except ApiError as exc:
                self._send_api_error(exc)
            return

        if path == "/api/queue/pause":
            try:
                res = self._remote_api().pause_queue()
                invalidate_overview_cache()
                self._send_json(res)
            except ApiError as exc:
                self._send_api_error(exc)
            return

        if path == "/api/queue/resume":
            try:
                req = self._read_json_body()
                raw_ids = req.get("task_ids")
                task_ids = [int(x) for x in raw_ids] if isinstance(raw_ids, list) and raw_ids else None
                res = self._remote_api().resume_paused_queue(
                    models=req.get("models"),
                    rounds=req.get("rounds"),
                    gemini_fps=req.get("gemini_fps"),
                    apply_current_config=bool(req.get("apply_current_config", True)),
                    task_ids=task_ids,
                )
                invalidate_overview_cache()
                self._send_json(res)
            except ApiError as exc:
                self._send_api_error(exc)
            return

        if path == "/api/queue/retry-failed":
            try:
                req = self._read_json_body()
                api = self._remote_api()
                qe = getattr(self.server, "question_editor", None)
                ov = build_overview(remote_api=api, question_editor=qe)
                raw_vids = req.get("video_ids")
                if isinstance(raw_vids, list) and raw_vids:
                    target_vids = [str(x).strip() for x in raw_vids if str(x).strip()]
                else:
                    target_vids = [
                        str(v["video_id"])
                        for v in ov.get("videos") or []
                        if (v.get("retry_info") or {}).get("can_retry")
                    ]
                items: list[dict[str, Any]] = []
                queued_cnt = 0
                skipped_cnt = 0
                for vid in target_vids:
                    try:
                        r = self._retry_single_video(vid, models=req.get("models"), overview_dict=ov)
                        items.append(r)
                        if r.get("already_active") or r.get("already_finished"):
                            skipped_cnt += 1
                        else:
                            queued_cnt += 1
                    except ApiError as exc:
                        skipped_cnt += 1
                        items.append({"ok": False, "video_id": vid, "error": exc.message})
                invalidate_overview_cache()
                self._send_json({
                    "ok": True,
                    "queued_count": queued_cnt,
                    "skipped_count": skipped_cnt,
                    "items": items,
                })
            except ApiError as exc:
                self._send_api_error(exc)
            return

        if path.startswith("/api/video/") and path.endswith("/retry"):
            vid = unquote(path[len("/api/video/"):-len("/retry")]).strip("/")
            try:
                req = self._read_json_body()
                res = self._retry_single_video(
                    vid,
                    models=req.get("models"),
                    batch_tag=req.get("batch_tag"),
                )
                invalidate_overview_cache()
                self._send_json(res)
            except ApiError as exc:
                self._send_api_error(exc)
            return

        if path == "/api/drive/refresh":
            snap = DRIVE_CACHE.trigger_refresh(wait=True)
            _, _, output_name_to_vid = scan_local_deliveries()
            for df in snap.get("files") or []:
                true_vid = output_name_to_vid.get(df.get("name", ""))
                if true_vid:
                    df["video_id"] = true_vid
            invalidate_overview_cache()
            self._send_json(snap)
            return

        if path == "/api/delivery/upload/init":
            try:
                req = self._read_json_body()
                res = self._pi_delivery_store().init_upload(req)
                self._send_json(res)
            except ApiError as exc:
                self._send_api_error(exc)
            return

        if path.startswith("/api/delivery/upload/complete/"):
            upload_id = unquote(path[len("/api/delivery/upload/complete/"):]).strip("/")
            try:
                res = self._pi_delivery_store().complete_upload(upload_id)
                invalidate_overview_cache()
                self._send_json(res)
            except ApiError as exc:
                self._send_api_error(exc)
            return

        if path.startswith("/api/delivery/upload/cancel/"):
            upload_id = unquote(path[len("/api/delivery/upload/cancel/"):]).strip("/")
            try:
                res = self._pi_delivery_store().cancel_upload(upload_id)
                self._send_json(res)
            except ApiError as exc:
                self._send_api_error(exc)
            return

        if path.startswith("/api/video/") and path.endswith("/questions"):
            vid = unquote(path[len("/api/video/"):-len("/questions")]).strip("/")
            try:
                req = self._read_json_body(max_bytes=4 * 1024 * 1024)
                card = req.get("card")
                if not isinstance(card, dict):
                    raise ApiError("请提供合法的 card JSON 对象", status=400)
                recheck_pi = bool(req.get("recheck_pi", False))
                note = str(req.get("note") or "")
                inbox_fn = req.get("inbox_filename")
                res = self._question_editor().save_questions(
                    vid,
                    card,
                    recheck_pi=recheck_pi,
                    note=note,
                    inbox_filename=str(inbox_fn) if inbox_fn else None,
                    run_pi_async=bool(req.get("async", True)),
                )
                invalidate_overview_cache()
                self._send_json(res)
            except ApiError as exc:
                self._send_api_error(exc)
            return

        if path.startswith("/api/delivery/") and path.endswith("/scores"):
            vid = unquote(path[len("/api/delivery/"):-len("/scores")]).strip("/")
            try:
                req = self._read_json_body(max_bytes=2 * 1024 * 1024)
                updates = req.get("updates")
                if not isinstance(updates, list) or not updates:
                    raise ApiError("请提供非空的 updates 列表", status=400)
                zp = self._resolve_delivery_zip(vid)
                fresh = update_delivery_scores(zp, updates)
                drive_snap = DRIVE_CACHE.snapshot()
                df, df_kind = match_drive_file_with_kind(
                    vid, fresh["meta"].get("video_title", ""), {"output_name": zp.name}, drive_snap.get("files", [])
                )
                fresh["drive"] = {
                    "uploaded": df is not None,
                    "match_kind": df_kind,
                    "file": df,
                    "folder_link": drive_snap.get("folder_link", DEFAULT_FOLDER_LINK),
                }
                invalidate_overview_cache()
                self._send_json(fresh)
            except ApiError as exc:
                self._send_api_error(exc)
            return

        if path.startswith("/api/delivery/") and path.endswith("/package"):
            vid = unquote(path[len("/api/delivery/"):-len("/package")]).strip("/")
            try:
                req = self._read_json_body(max_bytes=2 * 1024 * 1024)
                zp = self._resolve_delivery_zip(vid)
                if isinstance(req.get("updates"), list) and req["updates"]:
                    update_delivery_scores(zp, req["updates"])
                d_dir, r_dir, _ = self._delivery_dirs()
                pkg = package_delivery_zip(
                    zp,
                    deliveries_dir=d_dir,
                    receipts_dir=r_dir,
                    video_id=vid,
                    standardize_name=bool(req.get("standardize_name", True)),
                    clean_extra_members=bool(req.get("clean_extra_members", True)),
                    date_mmdd=str(req.get("date_mmdd") or "").strip() or None,
                )
                fresh = load_delivery_review(Path(pkg["zip_path"]))
                drive_snap = DRIVE_CACHE.snapshot()
                df, df_kind = match_drive_file_with_kind(
                    vid, fresh["meta"].get("video_title", ""), {"output_name": Path(pkg["zip_path"]).name}, drive_snap.get("files", [])
                )
                fresh["drive"] = {
                    "uploaded": df is not None,
                    "match_kind": df_kind,
                    "file": df,
                    "folder_link": drive_snap.get("folder_link", DEFAULT_FOLDER_LINK),
                }
                fresh["packaging"] = pkg
                invalidate_overview_cache()
                self._send_json(fresh)
            except ApiError as exc:
                self._send_api_error(exc)
            return

        if path.startswith("/api/delivery/") and path.endswith("/upload-gdrive"):
            vid = unquote(path[len("/api/delivery/"):-len("/upload-gdrive")]).strip("/")
            try:
                req = self._read_json_body(max_bytes=2 * 1024 * 1024)
                zp = self._resolve_delivery_zip(vid)
                # Optional inline save before upload if caller passes updates
                if isinstance(req.get("updates"), list) and req["updates"]:
                    update_delivery_scores(zp, req["updates"])
                d_dir, r_dir, p_root = self._delivery_dirs()
                notify_feishu = bool(req.get("notify_feishu", True))
                note = str(req.get("note") or "")
                auto_package = bool(req.get("auto_package", True))
                standardize_name = bool(req.get("standardize_name", True))
                clean_extra_members = bool(req.get("clean_extra_members", True))
                res = upload_delivery_to_gdrive(
                    zp,
                    project_root=p_root,
                    deliveries_dir=d_dir,
                    receipts_dir=r_dir,
                    video_id=vid,
                    notify_feishu=notify_feishu,
                    note=note,
                    auto_package=auto_package,
                    standardize_name=standardize_name,
                    clean_extra_members=clean_extra_members,
                )
                # Clear active pi recheck marker & mark receipt delivered after successful cloud upload
                try:
                    self._question_editor().clear_recheck_state(vid)
                    rfile = r_dir / f"{re.sub(r'[^A-Za-z0-9._-]', '_', vid)}_receipt.json"
                    if rfile.is_file():
                        rdata = read_json_safe(rfile)
                        if isinstance(rdata, dict):
                            rdata["status"] = "正式交付"
                            if res.get("zip_path"):
                                rdata["output"] = str(res["zip_path"])
                            atomic_write_json(rfile, rdata)
                except Exception:
                    pass
                drive_snap = DRIVE_CACHE.trigger_refresh(wait=True)
                res["drive"] = drive_snap
                invalidate_overview_cache()
                self._send_json(res)
            except ApiError as exc:
                self._send_api_error(exc)
            return

        if path == "/api/files/upload/init":
            try:
                req = self._read_json_body()
                res = self._general_store().init_upload(req)
                self._send_json(res)
            except ApiError as exc:
                self._send_api_error(exc)
            return

        if path.startswith("/api/files/upload/complete/"):
            upload_id = unquote(path[len("/api/files/upload/complete/"):]).strip("/")
            try:
                res = self._general_store().complete_upload(upload_id)
                self._send_json(res)
            except ApiError as exc:
                self._send_api_error(exc)
            return

        if path.startswith("/api/files/upload/cancel/"):
            upload_id = unquote(path[len("/api/files/upload/cancel/"):]).strip("/")
            try:
                res = self._general_store().cancel_upload(upload_id)
                self._send_json(res)
            except ApiError as exc:
                self._send_api_error(exc)
            return

        if path == "/api/upload/init":
            try:
                req = self._read_json_body()
                res = self._remote_api().init_upload(req)
                self._send_json(res)
            except ApiError as exc:
                self._send_api_error(exc)
            return

        if path.startswith("/api/upload/complete/"):
            upload_id = unquote(path[len("/api/upload/complete/"):]).strip("/")
            try:
                req = self._read_json_body()
                res = self._remote_api().complete_upload(upload_id, req)
                invalidate_overview_cache()
                self._send_json(res)
            except ApiError as exc:
                self._send_api_error(exc)
            return

        if path.startswith("/api/upload/cancel/"):
            upload_id = unquote(path[len("/api/upload/cancel/"):]).strip("/")
            try:
                res = self._remote_api().cancel_upload(upload_id)
                self._send_json(res)
            except ApiError as exc:
                self._send_api_error(exc)
            return

        if path.startswith("/api/job/") and path.endswith("/resume"):
            ident = unquote(path[len("/api/job/"):-len("/resume")]).strip("/")
            try:
                req = self._read_json_body()
                res = self._remote_api().resume_job(
                    ident,
                    retry_failures=bool(req.get("retry_failures", False)),
                    batch_tag=req.get("batch_tag"),
                    models=req.get("models"),
                    rounds=req.get("rounds"),
                )
                invalidate_overview_cache()
                self._send_json(res)
            except ApiError as exc:
                self._send_api_error(exc)
            return

        self.send_error(404)

    def do_PUT(self) -> None:
        parsed = urlsplit(self.path)
        path = parsed.path
        query = parse_qs(parsed.query)
        authed, _ = self._is_authorized(query)
        if not authed:
            self._send_json({"error": "unauthorized"}, status=401)
            return

        if self._handle_chunk_upload(path, query):
            return

        self.send_error(404)


def main() -> int:
    env_disp = os.environ.get("VQA_DASHBOARD_ENABLE_DISPATCHER", "false").strip().lower() in (
        "1", "true", "yes", "on"
    )
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--host", default=os.environ.get("VQA_DASHBOARD_HOST", "0.0.0.0"))
    parser.add_argument("--port", type=int, default=int(os.environ.get("VQA_DASHBOARD_PORT", "34832")))
    parser.add_argument(
        "--enable-dispatcher",
        action=argparse.BooleanOptionalAction,
        default=env_disp,
        help="Run embedded workflow dispatcher inside HTTP server (default: false; use vqa-worker.service instead)",
    )
    args = parser.parse_args()

    token = load_auth_token()
    remote_api = RemoteApiService(
        project_root=PROJECT_ROOT,
        workflow_dir=WORKFLOW_DIR,
        db_path=DASHBOARD_DIR / "remote_jobs.db",
        log_dir=DASHBOARD_DIR / "logs",
        start_dispatcher=bool(args.enable_dispatcher),
    )
    general_uploads = GeneralFileUploadStore(GENERAL_UPLOADS_DIR)
    question_editor = QuestionEditorService(
        project_root=PROJECT_ROOT,
        workflow_dir=WORKFLOW_DIR,
        deliveries_dir=DELIVERIES_DIR,
        receipts_dir=RECEIPTS_DIR,
        delivery_runs_dir=DELIVERY_RUNS_DIR,
        state_path=PI_RECHECK_STATE_FILE,
        log_dir=DASHBOARD_DIR / "logs",
    )
    pi_delivery_uploads = PiDeliveryUploadStore(
        DELIVERIES_DIR,
        RECEIPTS_DIR,
        on_registered=question_editor.clear_recheck_state,
    )
    server = AcceleratedHTTPServer((args.host, args.port), DashboardHandler)
    server.daemon_threads = True
    server.auth_token = token  # type: ignore[attr-defined]
    server.remote_api = remote_api  # type: ignore[attr-defined]
    server.general_uploads = general_uploads  # type: ignore[attr-defined]
    server.question_editor = question_editor  # type: ignore[attr-defined]
    server.pi_delivery_uploads = pi_delivery_uploads  # type: ignore[attr-defined]

    # Pre-warm Google Drive cache and overview file-stat cache in background
    DRIVE_CACHE.trigger_refresh(wait=False)
    threading.Thread(
        target=lambda: OVERVIEW_CACHE.get_json_bytes(remote_api, question_editor),
        name="overview-prewarm",
        daemon=True,
    ).start()

    disp_mode = "embedded" if args.enable_dispatcher else "external(decoupled)"
    print(
        f"VQA Dashboard listening on http://{args.host}:{args.port} "
        f"(auth={'token' if token else 'open'}, remote_api=enabled, dispatcher={disp_mode})",
        flush=True,
    )
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        remote_api.stop_dispatcher()
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
