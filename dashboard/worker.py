#!/usr/bin/env python3
"""Standalone VQA Workflow Queue Auto-Runner Worker (decoupled from dashboard HTTP server).

Polls dashboard/remote_jobs.db for queued tasks and runs VideoQA_Validation_Workflow/workflow.py
in its own independent process/cgroup. Stopping or restarting this worker never interrupts
the HTTP upload/dashboard server on :34832, and vice versa.
"""
from __future__ import annotations

import argparse
import fcntl
import json
import os
from pathlib import Path
import signal
import sys
import threading
import time

try:
    from dashboard.remote_api import RemoteApiService, now_iso
except ImportError:
    from remote_api import RemoteApiService, now_iso  # type: ignore[no-redef]


PROJECT_ROOT = Path(os.environ.get("VQA_WORKFLOW_ROOT") or Path(__file__).resolve().parent.parent).resolve()
DASHBOARD_DIR = Path(__file__).resolve().parent
WORKFLOW_DIR = PROJECT_ROOT / "VideoQA_Validation_Workflow"
DEFAULT_DB_PATH = DASHBOARD_DIR / "remote_jobs.db"
DEFAULT_LOG_DIR = DASHBOARD_DIR / "logs"
DEFAULT_LOCK_PATH = DASHBOARD_DIR / "worker.lock"


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--poll-sec",
        type=float,
        default=float(os.environ.get("VQA_WORKER_POLL_SEC", "2.0")),
        help="SQLite queue polling interval in seconds (default: 2.0)",
    )
    parser.add_argument(
        "--max-workers",
        type=int,
        default=None,
        help="Max concurrent workflow.py processes launched by this worker",
    )
    parser.add_argument(
        "--max-total-workflows",
        type=int,
        default=None,
        help="Max total workflow.py processes allowed on host",
    )
    parser.add_argument("--db-path", type=Path, default=DEFAULT_DB_PATH)
    parser.add_argument("--log-dir", type=Path, default=DEFAULT_LOG_DIR)
    parser.add_argument("--lock-path", type=Path, default=DEFAULT_LOCK_PATH)
    parser.add_argument("--runtime-config", type=Path, default=None, help="Optional JSON file for live hot-reload of concurrency limits")
    parser.add_argument("--no-reconcile-stale", action="store_true", help="Do not mark existing running DB rows as interrupted on startup (safe for booster workers)")
    parser.add_argument("--exit-when-idle", action="store_true", help="Exit cleanly once queued=0 and this worker has 0 active children for idle-grace-sec")
    parser.add_argument("--idle-grace-sec", type=float, default=20.0, help="Grace window before --exit-when-idle exits (default: 20s)")
    args = parser.parse_args()

    lock_path: Path = args.lock_path.resolve()
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    lock_fh = lock_path.open("a+b")
    try:
        fcntl.flock(lock_fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        sys.stderr.write(f"Another vqa-worker instance is already holding {lock_path}; exiting.\n")
        lock_fh.close()
        return 1

    stop_event = threading.Event()
    started_at = now_iso()
    lock_write_guard = threading.Lock()
    api_holder: dict[str, RemoteApiService] = {}

    def _write_lock_meta() -> None:
        svc = api_holder.get("api")
        if svc is None:
            return
        meta = {
            "pid": os.getpid(),
            "started_at": started_at,
            "updated_at": now_iso(),
            "max_workers": svc.max_workers,
            "max_total_workflows": svc.max_total_workflows,
            "slot_poll_sec": svc.slot_poll_sec,
        }
        with lock_write_guard:
            try:
                lock_fh.seek(0)
                lock_fh.truncate()
                lock_fh.write((json.dumps(meta, ensure_ascii=False) + "\n").encode("utf-8"))
                lock_fh.flush()
            except OSError:
                pass

    def _handle_signal(signum: int, _frame: object) -> None:
        print(f"vqa-worker received signal {signum}, shutting down gracefully...", flush=True)
        stop_event.set()

    def _handle_sighup(_signum: int, _frame: object) -> None:
        svc = api_holder.get("api")
        if svc is not None:
            svc.reload_runtime_limits(force=True)
            svc.notify_dispatcher()
            _write_lock_meta()

    signal.signal(signal.SIGTERM, _handle_signal)
    signal.signal(signal.SIGINT, _handle_signal)
    if hasattr(signal, "SIGHUP"):
        signal.signal(signal.SIGHUP, _handle_sighup)

    api = RemoteApiService(
        project_root=PROJECT_ROOT,
        workflow_dir=WORKFLOW_DIR,
        db_path=args.db_path,
        log_dir=args.log_dir,
        worker_lock_path=lock_path,
        runtime_config_path=args.runtime_config,
        max_workers=args.max_workers,
        max_total_workflows=args.max_total_workflows,
        slot_poll_sec=args.poll_sec,
        start_dispatcher=True,
        reconcile_stale=not args.no_reconcile_stale,
        on_limits_changed=_write_lock_meta,
    )
    api_holder["api"] = api
    _write_lock_meta()

    counts = api.store.count_tasks_by_status()
    print(
        f"VQA Worker started (pid={os.getpid()}, poll={api.slot_poll_sec}s, "
        f"max_workers={api.max_workers}, max_total_workflows={api.max_total_workflows}, "
        f"queued={counts.get('queued', 0)}, exit_when_idle={bool(args.exit_when_idle)})",
        flush=True,
    )

    exited_idle = False
    idle_since: float | None = None
    try:
        while not stop_event.is_set():
            stop_event.wait(timeout=1.0)
            if args.exit_when_idle and not stop_event.is_set():
                with api._active_lock:
                    my_active = api._active_workers
                q_count = api.store.count_tasks_by_status().get("queued", 0)
                if my_active == 0 and q_count == 0:
                    if idle_since is None:
                        idle_since = time.monotonic()
                    elif (time.monotonic() - idle_since) >= max(2.0, float(args.idle_grace_sec)):
                        print("VQA Worker idle grace reached (queued=0, active=0); exiting cleanly.", flush=True)
                        exited_idle = True
                        break
                else:
                    idle_since = None
    finally:
        api.stop_dispatcher(terminate_children=not exited_idle)
        try:
            fcntl.flock(lock_fh.fileno(), fcntl.LOCK_UN)
        except OSError:
            pass
        lock_fh.close()
        print("VQA Worker stopped cleanly.", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
