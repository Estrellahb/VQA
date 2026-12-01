"""Bounded local-machine runner that bridges Feishu uploads to workflow.py."""
from __future__ import annotations

import datetime as dt
import json
import logging
import os
from pathlib import Path
import subprocess
import threading
import time
from typing import Any, Callable

from .config import BridgeConfig
from .intake import find_existing_job_by_sha256, redact_secrets, sanitize_filename
from .state import BridgeState, now_iso


LOGGER = logging.getLogger("feishu_bridge.runner")
CN_TZ = dt.timezone(dt.timedelta(hours=8))


def count_host_workflow_processes(workflow_dir: Path) -> int:
    """Count active `workflow.py start|resume` processes on this Linux host via /proc."""
    proc_root = Path("/proc")
    if not proc_root.is_dir():
        return 0
    wf_path_str = str(workflow_dir.resolve())
    count = 0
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
            # Confirm it targets this workspace's workflow directory when readable
            try:
                cwd = os.readlink(entry / "cwd")
                if cwd != wf_path_str and not any(wf_path_str in p for p in parts):
                    continue
            except OSError:
                pass
            count += 1
        except OSError:
            continue
    return count


def read_job_detail(workflow_dir: Path, job_id: str) -> dict[str, Any] | None:
    job_dir = workflow_dir / "jobs" / job_id
    job_file = job_dir / "job.json"
    if not job_file.is_file():
        return None
    try:
        data = json.loads(job_file.read_text(encoding="utf-8"))
    except Exception:
        return None
    run_name = data.get("run_directory", "run")
    summary_file = job_dir / run_name / "summary.json"
    if summary_file.is_file():
        try:
            data["validation"] = json.loads(summary_file.read_text(encoding="utf-8"))
        except Exception:
            pass
    data["job_directory"] = str(job_dir)
    return data


def list_workflow_jobs(workflow_dir: Path, limit: int = 15) -> list[dict[str, Any]]:
    jobs_dir = workflow_dir / "jobs"
    if not jobs_dir.is_dir():
        return []
    result: list[dict[str, Any]] = []
    for job_file in sorted(jobs_dir.glob("*/job.json"), reverse=True)[:limit]:
        try:
            data = json.loads(job_file.read_text(encoding="utf-8"))
            result.append(data)
        except Exception:
            continue
    return result


def run_workflow_doctor(cfg: BridgeConfig) -> dict[str, Any]:
    cmd = [cfg.python_bin, "-X", "utf8", str(cfg.workflow_dir / "workflow.py"), "doctor"]
    proc = subprocess.run(
        cmd,
        cwd=str(cfg.workflow_dir),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=30,
    )
    if proc.returncode != 0:
        raise RuntimeError(f"workflow.py doctor failed (rc={proc.returncode}): {proc.stderr.strip()}")
    return json.loads(proc.stdout)


def format_job_summary_lines(job: dict[str, Any], workflow_dir: Path) -> list[str]:
    state = job.get("state", "unknown")
    state_labels = {
        "result_pass": "✅ 评估通过 · 已归档",
        "result_fail": "⚠️ 评估未通过 · 已归档",
        "ready": "🎉 正式提交包已就绪 (ready)",
        "prepared": "📦 已完成准备 (prepared)",
        "awaiting_review_or_completion": "📝 待人工复核或补跑",
        "awaiting_qc_confirmation": "📋 通过难度门槛，待确认原始 QC 报告",
        "difficulty_failed": "❌ 难度未达标 (difficulty_failed)",
        "blocked": "⛔ 已阻塞 (blocked)",
        "partial": "⏸️ 部分完成 · 有待补项 (partial)",
        "stopped": "⏹️ 已终止 · 可续跑 (stopped)",
        "received": "📥 已接收 (received)",
        "receiving": "⏳ 正在接收",
    }
    lines = [
        f"任务 ID: {job.get('id', '-')}",
        f"文件: {job.get('input_filename', '-')}",
        f"状态: {state_labels.get(state, state)}",
    ]

    val = job.get("validation") or {}
    if val.get("video_id"):
        lines.append(f"视频 ID: {val['video_id']}")
    models = val.get("models") or []
    if models:
        model_parts = []
        for m in models:
            name = m.get("model", "?")
            done_r = m.get("completed_rounds")
            passed_r = m.get("auto_passed_rounds")
            if done_r is not None:
                model_parts.append(f"{name}: 完成{done_r}轮/错题轮{passed_r}")
            else:
                model_parts.append(f"{name}: {m.get('status', m.get('auto_status', '?'))}")
        lines.append("模型进度: " + " | ".join(model_parts))

    if "review_rows" in job and job["review_rows"] is not None:
        lines.append(f"待人工复核条目: {job['review_rows']}")

    outcome = job.get("result_outcome")
    if isinstance(outcome, dict) and outcome.get("status"):
        lines.append(f"两轮判定: {outcome['status']}")

    out_rel = job.get("result_output") or job.get("output")
    if out_rel:
        lines.append(f"输出路径: {workflow_dir / out_rel}")

    if job.get("error"):
        lines.append(f"错误/阻塞原因: {job['error']}")

    return lines


class ValidationQueue:
    """Host-aware, bounded dispatcher for `workflow.py start` and `workflow.py resume`."""

    def __init__(
        self,
        cfg: BridgeConfig,
        state: BridgeState,
        on_update: Callable[[str, dict[str, Any], dict[str, Any] | None], None] | None = None,
    ):
        self.cfg = cfg
        self.state = state
        self.on_update = on_update
        self._stop_event = threading.Event()
        self._wake_event = threading.Event()
        self._active_lock = threading.Lock()
        self._active_workers = 0
        self._dispatcher: threading.Thread | None = None

    def start(self) -> None:
        interrupted = self.state.mark_stale_running_interrupted()
        if interrupted:
            LOGGER.warning("Marked %d stale running task(s) from previous run as interrupted.", interrupted)
        if self._dispatcher and self._dispatcher.is_alive():
            return
        self._stop_event.clear()
        self._dispatcher = threading.Thread(target=self._dispatch_loop, name="vqa-dispatcher", daemon=True)
        self._dispatcher.start()
        self._wake_event.set()
        LOGGER.info(
            "ValidationQueue started (bridge max_workers=%d, host max_total_workflows=%d, auto_run=%s, prepare_only=%s)",
            self.cfg.max_workers,
            self.cfg.max_total_workflows,
            self.cfg.auto_run,
            self.cfg.prepare_only,
        )

    def stop(self) -> None:
        self._stop_event.set()
        self._wake_event.set()
        if self._dispatcher and self._dispatcher.is_alive():
            self._dispatcher.join(timeout=3.0)

    def notify(self) -> None:
        self._wake_event.set()

    def active_count(self) -> int:
        with self._active_lock:
            return self._active_workers

    def enqueue_start(
        self,
        zip_path: Path,
        *,
        sha256: str,
        video_id: str,
        file_name: str,
        message_id: str,
        chat_id: str,
    ) -> tuple[dict[str, Any], bool, int]:
        task, created = self.state.enqueue_task(
            "start",
            str(zip_path),
            sha256=sha256,
            video_id=video_id,
            file_name=file_name,
            message_id=message_id,
            chat_id=chat_id,
        )
        pos = self.state.queue_position(int(task["id"])) if task["status"] == "queued" else 0
        if created:
            self.notify()
        return task, created, pos

    def enqueue_resume(
        self,
        job_id: str,
        *,
        message_id: str,
        chat_id: str,
    ) -> tuple[dict[str, Any], bool, int]:
        task, created = self.state.enqueue_task(
            "resume",
            job_id,
            job_id=job_id,
            file_name=job_id,
            message_id=message_id,
            chat_id=chat_id,
        )
        pos = self.state.queue_position(int(task["id"])) if task["status"] == "queued" else 0
        if created:
            self.notify()
        return task, created, pos

    def _can_launch_more(self) -> bool:
        with self._active_lock:
            if self._active_workers >= self.cfg.max_workers:
                return False
        host_active = count_host_workflow_processes(self.cfg.workflow_dir)
        return host_active < self.cfg.max_total_workflows

    def _dispatch_loop(self) -> None:
        while not self._stop_event.is_set():
            launched = False
            while not self._stop_event.is_set() and self._can_launch_more():
                task = self.state.pop_next_queued()
                if task is None:
                    break
                with self._active_lock:
                    self._active_workers += 1
                worker = threading.Thread(
                    target=self._run_task,
                    args=(task,),
                    name=f"vqa-worker-{task['id']}",
                    daemon=True,
                )
                worker.start()
                launched = True
                # Brief pause so newly spawned workflow.py appears in /proc before next slot check
                time.sleep(0.5)

            self._wake_event.wait(timeout=self.cfg.slot_poll_sec if not launched else 1.0)
            self._wake_event.clear()

    def _emit_update(self, event: str, task: dict[str, Any], job: dict[str, Any] | None) -> None:
        if self.on_update is None:
            return
        try:
            self.on_update(event, task, job)
        except Exception:
            LOGGER.exception("Callback on_update failed for task #%s (%s)", task.get("id"), event)

    def _run_task(self, task: dict[str, Any]) -> None:
        task_id = int(task["id"])
        action = task["action"]
        target = task["target"]
        secrets = self.cfg.secret_values()
        stamp = dt.datetime.now(CN_TZ).strftime("%Y%m%d_%H%M%S")
        stem = sanitize_filename(Path(task.get("file_name") or target).stem, fallback=f"task_{task_id}")
        log_path = self.cfg.log_dir / f"job_{task_id}_{stamp}_{stem}.log"

        cmd = [self.cfg.python_bin, "-X", "utf8", "-u", str(self.cfg.workflow_dir / "workflow.py")]
        if action == "start":
            cmd.extend(["start", target])
            if self.cfg.prepare_only:
                cmd.append("--prepare-only")
        elif action == "resume":
            cmd.extend(["resume", target])
            if self.cfg.prepare_only:
                cmd.append("--prepare-only")
        else:
            self.state.update_task(task_id, status="failed", error=f"Unsupported action: {action}", finished_at=now_iso())
            with self._active_lock:
                self._active_workers = max(0, self._active_workers - 1)
            self.notify()
            return

        self.state.update_task(task_id, log_path=str(log_path))
        task["log_path"] = str(log_path)
        self._emit_update("started", task, None)

        env = os.environ.copy()
        env["PYTHONIOENCODING"] = "utf-8"

        stdout_lines: list[str] = []
        returncode = -1
        run_error = ""
        try:
            LOGGER.info("Task #%d starting: %s", task_id, " ".join(cmd))
            with log_path.open("w", encoding="utf-8") as log_fh:
                log_fh.write(f"# started_at={now_iso()} cmd={' '.join(cmd)}\n")
                log_fh.flush()
                with subprocess.Popen(
                    cmd,
                    cwd=str(self.cfg.workflow_dir),
                    env=env,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.STDOUT,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                ) as proc:
                    assert proc.stdout is not None
                    for line in proc.stdout:
                        safe_line = redact_secrets(line, secrets)
                        log_fh.write(safe_line)
                        log_fh.flush()
                        stdout_lines.append(safe_line)
                    returncode = proc.wait()
                log_fh.write(f"\n# finished_at={now_iso()} returncode={returncode}\n")
        except Exception as exc:
            run_error = redact_secrets(str(exc), secrets)
            LOGGER.exception("Task #%d execution exception", task_id)

        job_detail = self._resolve_job_after_run(task, "".join(stdout_lines))
        job_id = (job_detail or {}).get("id") or task.get("job_id") or (target if action == "resume" else "")
        result_state = (job_detail or {}).get("state", "")
        result_output = (job_detail or {}).get("result_output") or (job_detail or {}).get("output") or ""
        if not run_error and returncode != 0:
            tail = "".join(stdout_lines[-8:]).strip()
            run_error = (job_detail or {}).get("error") or tail or f"workflow.py exited with code {returncode}"

        final_status = "done" if returncode == 0 else "failed"
        self.state.update_task(
            task_id,
            status=final_status,
            job_id=job_id,
            result_state=result_state,
            result_output=result_output,
            error=run_error[:1000],
            finished_at=now_iso(),
        )
        if task.get("message_id") and job_id:
            self.state.update_message(
                task["message_id"],
                job_id=job_id,
                status=result_state or final_status,
                error=run_error[:500],
            )

        updated_task = {
            **task,
            "status": final_status,
            "job_id": job_id,
            "result_state": result_state,
            "result_output": result_output,
            "error": run_error,
        }
        LOGGER.info(
            "Task #%d finished: status=%s rc=%d job_id=%s result_state=%s",
            task_id,
            final_status,
            returncode,
            job_id,
            result_state,
        )
        self._emit_update("finished", updated_task, job_detail)

        with self._active_lock:
            self._active_workers = max(0, self._active_workers - 1)
        self.notify()

    def _resolve_job_after_run(self, task: dict[str, Any], combined_output: str) -> dict[str, Any] | None:
        if task["action"] == "resume":
            return read_job_detail(self.cfg.workflow_dir, task["target"])

        sha = task.get("sha256") or ""
        if sha:
            existing = find_existing_job_by_sha256(self.cfg.jobs_dir, sha)
            if existing and existing.get("id"):
                return read_job_detail(self.cfg.workflow_dir, existing["id"]) or existing

        # Fallback: try parsing JSON output printed by workflow.py
        idx = combined_output.rfind("\n{")
        candidate = combined_output[idx + 1 :] if idx >= 0 else combined_output.strip()
        if candidate.startswith("{"):
            try:
                parsed = json.loads(candidate)
                if isinstance(parsed, dict) and parsed.get("id"):
                    return read_job_detail(self.cfg.workflow_dir, parsed["id"]) or parsed
            except Exception:
                pass
        return None
