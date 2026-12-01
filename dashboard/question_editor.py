#!/usr/bin/env python3
"""Question card (questions.json) editor & pi 1.6.12 re-QC trigger for VQA Dashboard.

Supports locating and atomically editing questions.json across:
  1. Local pi delivery ZIPs (deliveries/*.zip) — keeps inner *_VideoQA.zip and
     outer rollout/*/questions.json byte-identical, with backups in deliveries/.backups/.
  2. Latest pi run directories (delivery_runs/<vid>*/final.zip & questions.json).
  3. Inbox ZIPs (VideoQA_Validation_Workflow/inbox/*.zip) & latest matching job folder.

When triggered with `recheck_pi=True`, builds a fresh two-file final.zip under a new
delivery_runs/<vid>_r<N>/ directory and asynchronously runs pi 1.6.12:
  1. runtime/pi-1.6.12/scripts/tapflow.py prepare <final.zip> --work ... --reports ...
  2. runtime/pi-1.6.12/scripts/tapflow.py language-input --work ... --reports ...
and persists recheck status in dashboard/pi_recheck_state.json so the dashboard
transitions the video cleanly back into pi QC status.
"""
from __future__ import annotations

from datetime import datetime
import hashlib
import io
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from typing import Any
import zipfile

try:
    from dashboard.delivery_review import (
        _SUMMARY_CACHE,
        _SUMMARY_CACHE_LOCK,
        _ZIP_WRITE_LOCK,
        _find_questions_member,
        find_delivery_zip,
    )
    from dashboard.remote_api import ApiError, atomic_write_json, read_json_safe
except ImportError:
    from delivery_review import (  # type: ignore[no-redef]
        _SUMMARY_CACHE,
        _SUMMARY_CACHE_LOCK,
        _ZIP_WRITE_LOCK,
        _find_questions_member,
        find_delivery_zip,
    )
    from remote_api import ApiError, atomic_write_json, read_json_safe  # type: ignore[no-redef]


INNER_VIDEOQA_RE = re.compile(r"_VideoQA(?:_[^/]*)?\.zip$", re.I)


def _safe_id_slug(vid: str) -> str:
    return re.sub(r"[^A-Za-z0-9._-]", "_", str(vid or "").strip()) or "video"


def _now_str() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def _backup_file(path: Path, backup_dir: Path, tag: str = "qedit", keep: int = 5) -> Path:
    backup_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    bak = backup_dir / f"{path.stem}.{stamp}.{tag}{path.suffix}"
    shutil.copy2(path, bak)
    old = sorted(backup_dir.glob(f"{path.stem}.*.{tag}{path.suffix}"))
    for obs in old[:-keep]:
        obs.unlink(missing_ok=True)
    return bak


def _rewrite_zip_members(
    zip_path: Path,
    replacements: dict[str, bytes],
    *,
    backup_dir: Path,
    tag: str = "qedit",
) -> Path:
    """Stream-rewrite a ZIP file replacing specified members while preserving all others."""
    bak = _backup_file(zip_path, backup_dir, tag=tag)
    tmp_zip = zip_path.with_name(f".{zip_path.name}.tmp.{os.getpid()}.{int(time.time() * 1000)}")
    try:
        with zipfile.ZipFile(zip_path, "r") as zin, zipfile.ZipFile(tmp_zip, "w", allowZip64=True) as zout:
            for info in zin.infolist():
                new_info = zipfile.ZipInfo(filename=info.filename, date_time=info.date_time)
                new_info.compress_type = info.compress_type
                new_info.external_attr = info.external_attr
                if info.filename in replacements:
                    new_info.date_time = time.localtime(time.time())[:6]
                    zout.writestr(new_info, replacements[info.filename], compress_type=info.compress_type)
                else:
                    with zin.open(info, "r") as src, zout.open(new_info, "w") as dst:
                        shutil.copyfileobj(src, dst, length=1024 * 1024)
        with zipfile.ZipFile(tmp_zip, "r") as zchk:
            names = set(zchk.namelist())
            for k in replacements:
                if k not in names:
                    raise RuntimeError(f"重写后的 ZIP 缺少成员 {k}")
        os.replace(tmp_zip, zip_path)
    except Exception:
        tmp_zip.unlink(missing_ok=True)
        raise
    return bak


def _rewrite_inner_videoqa_zip(inner_bytes: bytes, new_q_bytes: bytes) -> bytes:
    """Update questions.json inside *_VideoQA.zip while keeping video.mp4 byte-identical."""
    fd, tmp_in = tempfile.mkstemp(prefix="vqa_inner_in_", suffix=".zip")
    os.close(fd)
    fd2, tmp_out = tempfile.mkstemp(prefix="vqa_inner_out_", suffix=".zip")
    os.close(fd2)
    p_in, p_out = Path(tmp_in), Path(tmp_out)
    try:
        p_in.write_bytes(inner_bytes)
        with zipfile.ZipFile(p_in, "r") as zin, zipfile.ZipFile(p_out, "w", allowZip64=True) as zout:
            replaced = False
            for info in zin.infolist():
                new_info = zipfile.ZipInfo(filename=info.filename, date_time=info.date_time)
                new_info.compress_type = info.compress_type
                new_info.external_attr = info.external_attr
                if info.filename == "questions.json" or info.filename.endswith("/questions.json"):
                    new_info.date_time = time.localtime(time.time())[:6]
                    zout.writestr(new_info, new_q_bytes, compress_type=zipfile.ZIP_DEFLATED)
                    replaced = True
                else:
                    with zin.open(info, "r") as src, zout.open(new_info, "w") as dst:
                        shutil.copyfileobj(src, dst, length=1024 * 1024)
            if not replaced:
                zout.writestr("questions.json", new_q_bytes, compress_type=zipfile.ZIP_DEFLATED)
        return p_out.read_bytes()
    finally:
        p_in.unlink(missing_ok=True)
        p_out.unlink(missing_ok=True)


def _extract_two_file_final_zip(source_kind: str, source_path: Path, target_final_zip: Path, new_q_bytes: bytes) -> None:
    """Materialize a clean two-file final.zip (video.mp4 + questions.json) for pi 1.6.12 prepare."""
    target_final_zip.parent.mkdir(parents=True, exist_ok=True)

    if source_kind == "delivery_zip":
        with zipfile.ZipFile(source_path, "r") as zf:
            inners = [
                n for n in zf.namelist()
                if not n.endswith("/") and not n.startswith("__MACOSX/") and INNER_VIDEOQA_RE.search(n)
            ]
            if not inners:
                raise RuntimeError("交付包中未找到内层 *_VideoQA.zip")
            with zf.open(inners[0], "r") as src, target_final_zip.open("wb") as dst:
                shutil.copyfileobj(src, dst, length=1024 * 1024)
        return

    if source_kind == "delivery_run":
        final_cand = source_path / "final.zip"
        if final_cand.is_file():
            shutil.copy2(final_cand, target_final_zip)
            return
        zips = sorted(source_path.glob("*_VideoQA*.zip"))
        if zips:
            shutil.copy2(zips[0], target_final_zip)
            return
        raise RuntimeError(f"运行目录 {source_path.name} 中未找到可用于 pi 准备的 final.zip")

    if source_kind == "inbox_zip":
        with zipfile.ZipFile(source_path, "r") as zin:
            video_members = [
                n for n in zin.namelist()
                if not n.endswith("/") and not n.startswith("__MACOSX/") and Path(n).name == "video.mp4"
            ]
            if not video_members:
                raise RuntimeError(f"入库包 {source_path.name} 中未找到 video.mp4")
            v_member = video_members[0]
            with zipfile.ZipFile(target_final_zip, "w", allowZip64=True) as zout:
                v_info = zipfile.ZipInfo(filename="video.mp4", date_time=time.localtime(time.time())[:6])
                v_info.compress_type = zipfile.ZIP_STORED
                with zin.open(v_member, "r") as src, zout.open(v_info, "w") as dst:
                    shutil.copyfileobj(src, dst, length=1024 * 1024)
                q_info = zipfile.ZipInfo(filename="questions.json", date_time=time.localtime(time.time())[:6])
                q_info.compress_type = zipfile.ZIP_DEFLATED
                zout.writestr(q_info, new_q_bytes, compress_type=zipfile.ZIP_DEFLATED)
        return

    raise RuntimeError(f"不支持的来源类型：{source_kind}")


def validate_question_card(card: Any) -> dict[str, Any]:
    """Validate structure of edited questions.json payload before writing."""
    if not isinstance(card, dict):
        raise ApiError("题卡内容必须是 JSON 对象", status=400)
    vid = str(card.get("video_id") or "").strip()
    if not vid:
        raise ApiError("video_id 不能为空", status=400)
    questions = card.get("questions")
    dialogues = card.get("dialogues")
    if questions is not None and not isinstance(questions, list):
        raise ApiError("questions 字段必须是数组", status=400)
    if dialogues is not None and not isinstance(dialogues, list):
        raise ApiError("dialogues 字段必须是数组", status=400)
    if not (questions or dialogues):
        raise ApiError("questions 与 dialogues 不能同时为空", status=400)

    def _check_evidence(ev_list: Any, label: str) -> None:
        if ev_list is None:
            return
        if not isinstance(ev_list, list):
            raise ApiError(f"{label} 的 evidence 必须是数组", status=400)
        for idx, ev in enumerate(ev_list, 1):
            if not isinstance(ev, dict):
                raise ApiError(f"{label} 第 {idx} 条 evidence 必须是对象", status=400)
            for tk in ("start_sec", "end_sec"):
                if tk in ev and ev[tk] is not None and ev[tk] != "":
                    try:
                        float(ev[tk])
                    except (TypeError, ValueError) as exc:
                        raise ApiError(f"{label} 第 {idx} 条 evidence 的 {tk} 必须是数字", status=400) from exc

    for idx, q in enumerate(questions or [], 1):
        if not isinstance(q, dict):
            raise ApiError(f"questions[{idx}] 必须是对象", status=400)
        qid = str(q.get("question_id") or f"Q{idx:02d}")
        _check_evidence(q.get("evidence"), qid)
        for inst_i, inst in enumerate(q.get("instances") or q.get("time_points") or [], 1):
            if isinstance(inst, dict):
                _check_evidence(inst.get("evidence"), f"{qid}_I{inst_i:02d}")

    for d_i, dlg in enumerate(dialogues or [], 1):
        turns = dlg if isinstance(dlg, list) else (dlg.get("turns") if isinstance(dlg, dict) else [])
        for t_i, turn in enumerate(turns or [], 1):
            if isinstance(turn, dict):
                _check_evidence(turn.get("evidence"), f"对话{d_i}-轮{t_i}")

    return card


class QuestionEditorService:
    """Manages loading/editing questions.json and triggering pi 1.6.12 re-QC."""

    def __init__(
        self,
        *,
        project_root: Path,
        workflow_dir: Path,
        deliveries_dir: Path,
        receipts_dir: Path,
        delivery_runs_dir: Path,
        state_path: Path,
        log_dir: Path,
    ) -> None:
        self.project_root = project_root.resolve()
        self.workflow_dir = workflow_dir.resolve()
        self.deliveries_dir = deliveries_dir.resolve()
        self.receipts_dir = receipts_dir.resolve()
        self.delivery_runs_dir = delivery_runs_dir.resolve()
        self.state_path = state_path.resolve()
        self.log_dir = log_dir.resolve()
        self.pi_tapflow = (
            self.project_root
            / "videoqa-case-delivery"
            / "runtime"
            / "pi-1.6.12"
            / "scripts"
            / "tapflow.py"
        )
        self._state_lock = threading.RLock()

    def _read_all_rechecks(self) -> dict[str, dict[str, Any]]:
        with self._state_lock:
            data = read_json_safe(self.state_path)
            return dict(data) if isinstance(data, dict) else {}

    def get_recheck_states(self) -> dict[str, dict[str, Any]]:
        return self._read_all_rechecks()

    def get_recheck_state(self, video_id: str) -> dict[str, Any] | None:
        return self._read_all_rechecks().get(str(video_id))

    def _set_recheck_state(self, video_id: str, entry: dict[str, Any]) -> None:
        with self._state_lock:
            all_st = self._read_all_rechecks()
            all_st[str(video_id)] = entry
            atomic_write_json(self.state_path, all_st)

    def clear_recheck_state(self, video_id: str) -> None:
        with self._state_lock:
            all_st = self._read_all_rechecks()
            if str(video_id) in all_st:
                all_st.pop(str(video_id), None)
                atomic_write_json(self.state_path, all_st)

    def _find_latest_run_dir(self, video_id: str) -> Path | None:
        if not self.delivery_runs_dir.is_dir():
            return None
        vid = str(video_id).strip()
        slug = _safe_id_slug(vid)
        matched: list[tuple[int, float, Path]] = []
        pat = re.compile(rf"^(?:{re.escape(vid)}|{re.escape(slug)})(?:_r(\d+)|_v\d+|_.*)?$")
        for d in self.delivery_runs_dir.iterdir():
            if not d.is_dir():
                continue
            m = pat.fullmatch(d.name)
            if not m:
                continue
            has_usable = (
                (d / "final.zip").is_file()
                or (d / "questions.json").is_file()
                or bool(list(d.glob("*_VideoQA*.zip")))
            )
            if not has_usable:
                continue
            rnum = int(m.group(1)) if m.group(1) else (100 if "_v" in d.name else 1)
            matched.append((rnum, d.stat().st_mtime, d))
        if not matched:
            return None
        matched.sort(key=lambda x: (x[0], x[1]), reverse=True)
        return matched[0][2]

    def _next_run_dir(self, video_id: str) -> Path:
        self.delivery_runs_dir.mkdir(parents=True, exist_ok=True)
        slug = _safe_id_slug(video_id)
        max_r = 0
        pat = re.compile(rf"^{re.escape(slug)}_r(\d+)$")
        for d in self.delivery_runs_dir.iterdir():
            if not d.is_dir():
                continue
            m = pat.fullmatch(d.name)
            if m:
                max_r = max(max_r, int(m.group(1)))
            elif d.name == slug or d.name.startswith(f"{slug}_"):
                max_r = max(max_r, 1)
        nxt = max_r + 1
        while (self.delivery_runs_dir / f"{slug}_r{nxt}").exists():
            nxt += 1
        return self.delivery_runs_dir / f"{slug}_r{nxt}"

    def _find_inbox_zip(self, video_id: str, inbox_filename: str | None = None) -> Path | None:
        inbox_dir = self.workflow_dir / "inbox"
        if not inbox_dir.is_dir():
            return None
        if inbox_filename:
            cand = inbox_dir / inbox_filename
            if cand.is_file():
                return cand
        vid = str(video_id).strip()
        # Match by filename patterns first
        for z in sorted(inbox_dir.glob("*.zip"), key=lambda p: p.stat().st_mtime, reverse=True):
            stem = z.stem
            if (
                re.search(rf"(?:^|_){re.escape(vid)}(?:$|_out|_r\d+)", stem)
                or stem.endswith(f"_{vid}")
            ):
                return z
        # Fallback: inspect questions.json video_id
        for z in sorted(inbox_dir.glob("*.zip"), key=lambda p: p.stat().st_mtime, reverse=True):
            try:
                with zipfile.ZipFile(z, "r") as zf:
                    qm = _find_questions_member(zf)
                    if qm:
                        qdoc = json.loads(zf.read(qm).decode("utf-8-sig"))
                        if isinstance(qdoc, dict) and str(qdoc.get("video_id") or "") == vid:
                            return z
            except Exception:
                continue
        return None

    def locate_source(self, video_id: str, *, inbox_filename: str | None = None) -> dict[str, Any]:
        """Locate the primary editable questions.json source for video_id."""
        vid = str(video_id or "").strip()
        if not vid:
            raise ApiError("缺少 video_id", status=400)

        # 1. Delivery ZIP
        dz = find_delivery_zip(vid, self.deliveries_dir, self.receipts_dir)
        if dz and dz.is_file():
            return {
                "kind": "delivery_zip",
                "path": dz,
                "label": f"交付包：{dz.name}",
                "has_delivery_zip": True,
            }

        # 2. Latest delivery_runs dir
        rdir = self._find_latest_run_dir(vid)
        if rdir is not None:
            return {
                "kind": "delivery_run",
                "path": rdir,
                "label": f"pi 质检目录：{rdir.name}",
                "has_delivery_zip": False,
            }

        # 3. Inbox ZIP
        iz = self._find_inbox_zip(vid, inbox_filename=inbox_filename)
        if iz is not None:
            return {
                "kind": "inbox_zip",
                "path": iz,
                "label": f"收件箱压缩包：{iz.name}",
                "has_delivery_zip": False,
            }

        raise ApiError(f"未找到视频 {vid} 可编辑的 questions.json 来源（无交付包、质检目录或收件箱 ZIP）", status=404)

    def _read_card_from_source(self, src: dict[str, Any]) -> dict[str, Any]:
        kind = src["kind"]
        path: Path = src["path"]
        if kind == "delivery_zip":
            with zipfile.ZipFile(path, "r") as zf:
                qm = _find_questions_member(zf)
                if not qm:
                    raise ApiError("交付包中缺少 questions.json", status=404)
                return json.loads(zf.read(qm).decode("utf-8-sig"))

        if kind == "delivery_run":
            q_direct = path / "questions.json"
            if q_direct.is_file():
                return json.loads(q_direct.read_text(encoding="utf-8-sig"))
            for zcand in [path / "final.zip", *sorted(path.glob("*_VideoQA*.zip"))]:
                if zcand.is_file():
                    with zipfile.ZipFile(zcand, "r") as zf:
                        qm = _find_questions_member(zf)
                        if qm:
                            return json.loads(zf.read(qm).decode("utf-8-sig"))
            raise ApiError(f"质检目录 {path.name} 中未找到 questions.json", status=404)

        if kind == "inbox_zip":
            with zipfile.ZipFile(path, "r") as zf:
                qm = _find_questions_member(zf)
                if not qm:
                    raise ApiError(f"压缩包 {path.name} 中缺少 questions.json", status=404)
                return json.loads(zf.read(qm).decode("utf-8-sig"))

        raise ApiError(f"未知来源类型：{kind}", status=500)

    def load_questions(self, video_id: str, *, inbox_filename: str | None = None) -> dict[str, Any]:
        src = self.locate_source(video_id, inbox_filename=inbox_filename)
        card = self._read_card_from_source(src)
        return {
            "ok": True,
            "video_id": str(video_id),
            "source_kind": src["kind"],
            "source_path": str(src["path"]),
            "source_label": src["label"],
            "has_delivery_zip": src["has_delivery_zip"],
            "card": card,
            "recheck_state": self.get_recheck_state(video_id),
        }

    def _run_pi_recheck_bg(
        self,
        *,
        video_id: str,
        run_dir: Path,
        source_kind: str,
        source_path: Path,
        new_q_bytes: bytes,
        note: str,
        triggered_at: str,
        triggered_ts: float,
    ) -> None:
        self.log_dir.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        log_path = self.log_dir / f"pi_recheck_{_safe_id_slug(video_id)}_{stamp}.log"
        entry: dict[str, Any] = {
            "video_id": str(video_id),
            "run_id": run_dir.name,
            "run_dir": str(run_dir),
            "status": "running",
            "stage_text": "pi 1.6.12 准备中",
            "triggered_at": triggered_at,
            "triggered_ts": triggered_ts,
            "updated_at": _now_str(),
            "note": note,
            "source_kind": source_kind,
            "source_path": str(source_path),
            "log_path": str(log_path),
            "error": None,
        }
        self._set_recheck_state(video_id, entry)

        logs: list[str] = [
            f"[{_now_str()}] Start pi 1.6.12 re-QC for video_id={video_id}, run_id={run_dir.name}",
            f"source=({source_kind}) {source_path}",
            f"note={note}",
        ]
        try:
            if not self.pi_tapflow.is_file():
                raise RuntimeError(f"未找到 pi 1.6.12 tapflow.py：{self.pi_tapflow}")

            run_dir.mkdir(parents=True, exist_ok=True)
            work_dir = run_dir / "work"
            reports_dir = run_dir / "reports"
            final_zip = run_dir / "final.zip"

            _extract_two_file_final_zip(source_kind, source_path, final_zip, new_q_bytes)
            (run_dir / "questions.json").write_bytes(new_q_bytes)
            logs.append(f"[{_now_str()}] Materialized {final_zip} ({final_zip.stat().st_size} bytes)")

            py = sys.executable
            # Step 1: tapflow.py prepare
            cmd1 = [
                py, "-B", str(self.pi_tapflow),
                "prepare", str(final_zip),
                "--work", str(work_dir),
                "--reports", str(reports_dir),
            ]
            logs.append(f"[{_now_str()}] Running: {' '.join(cmd1)}")
            r1 = subprocess.run(cmd1, cwd=str(self.project_root), capture_output=True, text=True, timeout=300)
            logs.append(f"--- prepare rc={r1.returncode} ---")
            if r1.stdout:
                logs.append(r1.stdout.strip())
            if r1.stderr:
                logs.append(r1.stderr.strip())

            if r1.returncode != 0:
                tail = "\n".join((r1.stderr or r1.stdout or "").strip().splitlines()[-8:])
                entry["status"] = "failed"
                entry["stage_text"] = "pi 1.6.12 准备/格式未通过"
                entry["error"] = tail or f"tapflow prepare exit {r1.returncode}"
                entry["updated_at"] = _now_str()
                log_path.write_text("\n".join(logs) + "\n", encoding="utf-8")
                self._set_recheck_state(video_id, entry)
                return

            # Step 2: tapflow.py language-input
            cmd2 = [
                py, "-B", str(self.pi_tapflow),
                "language-input",
                "--work", str(work_dir),
                "--reports", str(reports_dir),
            ]
            logs.append(f"[{_now_str()}] Running: {' '.join(cmd2)}")
            r2 = subprocess.run(cmd2, cwd=str(self.project_root), capture_output=True, text=True, timeout=300)
            logs.append(f"--- language-input rc={r2.returncode} ---")
            if r2.stdout:
                logs.append(r2.stdout.strip())
            if r2.stderr:
                logs.append(r2.stderr.strip())

            entry["updated_at"] = _now_str()
            if r2.returncode == 0:
                entry["status"] = "prepared"
                entry["stage_text"] = "已回 pi 1.6.12（格式通过，待查画面/逐题）"
                entry["error"] = None
            else:
                # Format passed, language-input had a warning/error
                tail = "\n".join((r2.stderr or r2.stdout or "").strip().splitlines()[-8:])
                entry["status"] = "prepared"
                entry["stage_text"] = "已回 pi 1.6.12（格式通过，language-input 需留意）"
                entry["error"] = tail or f"language-input exit {r2.returncode}"

            log_path.write_text("\n".join(logs) + "\n", encoding="utf-8")
            self._set_recheck_state(video_id, entry)
        except Exception as exc:
            logs.append(f"[{_now_str()}] ERROR: {exc}")
            try:
                log_path.write_text("\n".join(logs) + "\n", encoding="utf-8")
            except Exception:
                pass
            entry["status"] = "failed"
            entry["stage_text"] = "pi 1.6.12 触发失败"
            entry["error"] = str(exc)
            entry["updated_at"] = _now_str()
            self._set_recheck_state(video_id, entry)

    def save_questions(
        self,
        video_id: str,
        card: dict[str, Any],
        *,
        recheck_pi: bool = False,
        note: str = "",
        inbox_filename: str | None = None,
        run_pi_async: bool = True,
    ) -> dict[str, Any]:
        """Atomically save edited questions.json and optionally return video to pi 1.6.12 QC."""
        validated = validate_question_card(card)
        src = self.locate_source(video_id, inbox_filename=inbox_filename)
        new_q_bytes = (json.dumps(validated, ensure_ascii=False, indent=2) + "\n").encode("utf-8")

        kind = src["kind"]
        path: Path = src["path"]
        backup_paths: list[str] = []

        with _ZIP_WRITE_LOCK:
            if kind == "delivery_zip":
                with zipfile.ZipFile(path, "r") as zf:
                    qm = _find_questions_member(zf)
                    if not qm:
                        raise ApiError("交付包中缺少 rollout/*/questions.json", status=404)
                    inners = [
                        n for n in zf.namelist()
                        if not n.endswith("/") and not n.startswith("__MACOSX/") and INNER_VIDEOQA_RE.search(n)
                    ]
                    replacements: dict[str, bytes] = {qm: new_q_bytes}
                    new_inner_sha = ""
                    if inners:
                        inner_name = inners[0]
                        new_inner_bytes = _rewrite_inner_videoqa_zip(zf.read(inner_name), new_q_bytes)
                        new_inner_sha = hashlib.sha256(new_inner_bytes).hexdigest()
                        replacements[inner_name] = new_inner_bytes
                bak = _rewrite_zip_members(path, replacements, backup_dir=path.parent / ".backups", tag="qedit")
                backup_paths.append(str(bak))

                # Clear summary cache for delivery zip
                resolved = str(path.resolve())
                with _SUMMARY_CACHE_LOCK:
                    for k in [k for k in _SUMMARY_CACHE if k[0] == resolved]:
                        _SUMMARY_CACHE.pop(k, None)

                # Update receipt inner_sha256 & status if exists
                if new_inner_sha and self.receipts_dir.is_dir():
                    rfile = self.receipts_dir / f"{_safe_id_slug(video_id)}_receipt.json"
                    if rfile.is_file():
                        rdata = read_json_safe(rfile)
                        if isinstance(rdata, dict):
                            rdata["inner_sha256"] = new_inner_sha
                            rdata["video_title"] = str(validated.get("video_title") or rdata.get("video_title") or "")
                            rdata["video_category"] = str(validated.get("video_category") or rdata.get("video_category") or "")
                            if recheck_pi:
                                rdata["status"] = "待重新 pi 质检"
                            atomic_write_json(rfile, rdata)

            elif kind == "delivery_run":
                q_direct = path / "questions.json"
                if q_direct.is_file():
                    bak = _backup_file(q_direct, path / ".backups", tag="qedit")
                    backup_paths.append(str(bak))
                    tmp_q = q_direct.with_name(f".questions.{os.getpid()}.tmp")
                    tmp_q.write_bytes(new_q_bytes)
                    os.replace(tmp_q, q_direct)
                for zcand in [path / "final.zip", *sorted(path.glob("*_VideoQA*.zip"))]:
                    if zcand.is_file():
                        with zipfile.ZipFile(zcand, "r") as zf:
                            qm = _find_questions_member(zf)
                        if qm:
                            bak = _rewrite_zip_members(
                                zcand,
                                {qm: new_q_bytes},
                                backup_dir=path / ".backups",
                                tag="qedit",
                            )
                            backup_paths.append(str(bak))

            elif kind == "inbox_zip":
                with zipfile.ZipFile(path, "r") as zf:
                    qm = _find_questions_member(zf)
                    if not qm:
                        raise ApiError(f"入库压缩包 {path.name} 中缺少 questions.json", status=404)
                bak = _rewrite_zip_members(path, {qm: new_q_bytes}, backup_dir=path.parent / ".backups", tag="qedit")
                backup_paths.append(str(bak))

        recheck_info: dict[str, Any] | None = None
        if recheck_pi:
            run_dir = self._next_run_dir(video_id)
            trig_at = _now_str()
            trig_ts = time.time()
            recheck_info = {
                "video_id": str(video_id),
                "run_id": run_dir.name,
                "run_dir": str(run_dir),
                "status": "running",
                "stage_text": "pi 1.6.12 准备中",
                "triggered_at": trig_at,
                "triggered_ts": trig_ts,
                "updated_at": trig_at,
                "note": note.strip(),
                "source_kind": kind,
                "source_path": str(path),
                "error": None,
            }
            self._set_recheck_state(video_id, recheck_info)

            if run_pi_async:
                t = threading.Thread(
                    target=self._run_pi_recheck_bg,
                    kwargs=dict(
                        video_id=str(video_id),
                        run_dir=run_dir,
                        source_kind=kind,
                        source_path=path,
                        new_q_bytes=new_q_bytes,
                        note=note.strip(),
                        triggered_at=trig_at,
                        triggered_ts=trig_ts,
                    ),
                    name=f"pi-recheck-{_safe_id_slug(video_id)}",
                    daemon=True,
                )
                t.start()
            else:
                self._run_pi_recheck_bg(
                    video_id=str(video_id),
                    run_dir=run_dir,
                    source_kind=kind,
                    source_path=path,
                    new_q_bytes=new_q_bytes,
                    note=note.strip(),
                    triggered_at=trig_at,
                    triggered_ts=trig_ts,
                )
                recheck_info = self.get_recheck_state(video_id)

        return {
            "ok": True,
            "video_id": str(video_id),
            "source_kind": kind,
            "source_path": str(path),
            "source_label": src["label"],
            "has_delivery_zip": src["has_delivery_zip"],
            "saved_at": _now_str(),
            "backup_paths": backup_paths,
            "recheck_triggered": bool(recheck_pi),
            "recheck_state": recheck_info or self.get_recheck_state(video_id),
            "card": validated,
        }
