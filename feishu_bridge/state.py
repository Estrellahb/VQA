"""SQLite state store for Feishu message deduplication and validation task queueing."""
from __future__ import annotations

import datetime as dt
from pathlib import Path
import sqlite3
import threading
from typing import Any


CN_TZ = dt.timezone(dt.timedelta(hours=8))


def now_iso() -> str:
    return dt.datetime.now(CN_TZ).isoformat(timespec="seconds")


class BridgeState:
    def __init__(self, db_path: Path):
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(str(self.db_path), check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.execute("PRAGMA busy_timeout=5000")
        self._init_schema()

    def _init_schema(self) -> None:
        with self._lock:
            self._conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS messages (
                    message_id TEXT PRIMARY KEY,
                    chat_id TEXT NOT NULL DEFAULT '',
                    msg_type TEXT NOT NULL DEFAULT '',
                    file_key TEXT NOT NULL DEFAULT '',
                    file_name TEXT NOT NULL DEFAULT '',
                    sha256 TEXT NOT NULL DEFAULT '',
                    size_bytes INTEGER NOT NULL DEFAULT 0,
                    saved_path TEXT NOT NULL DEFAULT '',
                    category TEXT NOT NULL DEFAULT '',
                    status TEXT NOT NULL DEFAULT 'received',
                    job_id TEXT NOT NULL DEFAULT '',
                    error TEXT NOT NULL DEFAULT '',
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS queue_tasks (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    action TEXT NOT NULL,
                    target TEXT NOT NULL,
                    sha256 TEXT NOT NULL DEFAULT '',
                    video_id TEXT NOT NULL DEFAULT '',
                    file_name TEXT NOT NULL DEFAULT '',
                    message_id TEXT NOT NULL DEFAULT '',
                    chat_id TEXT NOT NULL DEFAULT '',
                    status TEXT NOT NULL DEFAULT 'queued',
                    job_id TEXT NOT NULL DEFAULT '',
                    result_state TEXT NOT NULL DEFAULT '',
                    result_output TEXT NOT NULL DEFAULT '',
                    log_path TEXT NOT NULL DEFAULT '',
                    error TEXT NOT NULL DEFAULT '',
                    created_at TEXT NOT NULL,
                    started_at TEXT NOT NULL DEFAULT '',
                    finished_at TEXT NOT NULL DEFAULT ''
                );

                CREATE INDEX IF NOT EXISTS idx_queue_status ON queue_tasks(status, id);
                CREATE INDEX IF NOT EXISTS idx_queue_sha ON queue_tasks(sha256, status);
                """
            )
            self._conn.commit()

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    def claim_message(
        self,
        message_id: str,
        chat_id: str,
        msg_type: str,
        file_key: str = "",
        file_name: str = "",
    ) -> bool:
        """Atomically record message_id. Returns False if already claimed."""
        ts = now_iso()
        with self._lock:
            cur = self._conn.execute(
                """
                INSERT OR IGNORE INTO messages
                    (message_id, chat_id, msg_type, file_key, file_name, status, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, 'downloading', ?, ?)
                """,
                (message_id, chat_id, msg_type, file_key, file_name, ts, ts),
            )
            self._conn.commit()
            return cur.rowcount == 1

    def update_message(self, message_id: str, **fields: Any) -> None:
        if not fields:
            return
        fields["updated_at"] = now_iso()
        cols = ", ".join(f"{k} = ?" for k in fields)
        vals = list(fields.values()) + [message_id]
        with self._lock:
            self._conn.execute(f"UPDATE messages SET {cols} WHERE message_id = ?", vals)
            self._conn.commit()

    def get_message(self, message_id: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM messages WHERE message_id = ?", (message_id,)
            ).fetchone()
            return dict(row) if row else None

    def active_task_for_sha(self, sha256: str) -> dict[str, Any] | None:
        if not sha256:
            return None
        with self._lock:
            row = self._conn.execute(
                """
                SELECT * FROM queue_tasks
                WHERE sha256 = ? AND status IN ('queued', 'running')
                ORDER BY id DESC LIMIT 1
                """,
                (sha256,),
            ).fetchone()
            return dict(row) if row else None

    def active_task_for_job(self, job_id: str) -> dict[str, Any] | None:
        if not job_id:
            return None
        with self._lock:
            row = self._conn.execute(
                """
                SELECT * FROM queue_tasks
                WHERE (job_id = ? OR (action = 'resume' AND target = ?))
                  AND status IN ('queued', 'running')
                ORDER BY id DESC LIMIT 1
                """,
                (job_id, job_id),
            ).fetchone()
            return dict(row) if row else None

    def enqueue_task(
        self,
        action: str,
        target: str,
        *,
        sha256: str = "",
        video_id: str = "",
        file_name: str = "",
        message_id: str = "",
        chat_id: str = "",
        job_id: str = "",
    ) -> tuple[dict[str, Any], bool]:
        """Enqueue a start/resume task. Returns (task_row, created)."""
        with self._lock:
            if action == "start" and sha256:
                existing = self.active_task_for_sha(sha256)
                if existing:
                    return existing, False
            if action == "resume":
                existing = self.active_task_for_job(target)
                if existing:
                    return existing, False
            ts = now_iso()
            cur = self._conn.execute(
                """
                INSERT INTO queue_tasks
                    (action, target, sha256, video_id, file_name, message_id, chat_id, status, job_id, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, 'queued', ?, ?)
                """,
                (action, target, sha256, video_id, file_name, message_id, chat_id, job_id, ts),
            )
            self._conn.commit()
            task_id = cur.lastrowid
            row = self._conn.execute("SELECT * FROM queue_tasks WHERE id = ?", (task_id,)).fetchone()
            return dict(row), True

    def pop_next_queued(self) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM queue_tasks WHERE status = 'queued' ORDER BY id ASC LIMIT 1"
            ).fetchone()
            if not row:
                return None
            ts = now_iso()
            self._conn.execute(
                "UPDATE queue_tasks SET status = 'running', started_at = ? WHERE id = ?",
                (ts, row["id"]),
            )
            self._conn.commit()
            updated = self._conn.execute(
                "SELECT * FROM queue_tasks WHERE id = ?", (row["id"],)
            ).fetchone()
            return dict(updated)

    def update_task(self, task_id: int, **fields: Any) -> None:
        if not fields:
            return
        cols = ", ".join(f"{k} = ?" for k in fields)
        vals = list(fields.values()) + [task_id]
        with self._lock:
            self._conn.execute(f"UPDATE queue_tasks SET {cols} WHERE id = ?", vals)
            self._conn.commit()

    def mark_stale_running_interrupted(self) -> int:
        """On startup, mark previous daemon's unfinished 'running' rows as interrupted (no blind auto-retry)."""
        ts = now_iso()
        with self._lock:
            cur = self._conn.execute(
                """
                UPDATE queue_tasks
                SET status = 'interrupted',
                    error = CASE WHEN error = '' THEN 'Bridge restarted while task was running; inspect job and use /resume if needed' ELSE error END,
                    finished_at = ?
                WHERE status = 'running'
                """,
                (ts,),
            )
            self._conn.commit()
            return cur.rowcount

    def queue_position(self, task_id: int) -> int:
        with self._lock:
            row = self._conn.execute(
                "SELECT COUNT(*) AS cnt FROM queue_tasks WHERE status = 'queued' AND id <= ?",
                (task_id,),
            ).fetchone()
            return int(row["cnt"]) if row else 0

    def list_tasks(self, statuses: tuple[str, ...] | None = None, limit: int = 20) -> list[dict[str, Any]]:
        with self._lock:
            if statuses:
                placeholders = ",".join("?" for _ in statuses)
                rows = self._conn.execute(
                    f"SELECT * FROM queue_tasks WHERE status IN ({placeholders}) ORDER BY id DESC LIMIT ?",
                    (*statuses, limit),
                ).fetchall()
            else:
                rows = self._conn.execute(
                    "SELECT * FROM queue_tasks ORDER BY id DESC LIMIT ?", (limit,)
                ).fetchall()
            return [dict(r) for r in rows]

    def count_by_status(self) -> dict[str, int]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT status, COUNT(*) AS cnt FROM queue_tasks GROUP BY status"
            ).fetchall()
            return {str(r["status"]): int(r["cnt"]) for r in rows}
