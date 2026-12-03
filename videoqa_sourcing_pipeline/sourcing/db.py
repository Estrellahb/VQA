"""SQLite 4-layer deduplication registry & candidate lifecycle store."""

from __future__ import annotations

import csv
import hashlib
import json
import re
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlencode, urlparse, urlunparse


def utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def normalize_title(title: str) -> str:
    s = (title or "").lower()
    s = re.sub(r"\[[^\]]*\]", " ", s)
    s = re.sub(r"\.(mp4|mkv|webm|mov|m4v)$", "", s)
    s = re.sub(r"[^a-z0-9\u4e00-\u9fff]+", " ", s)
    return re.sub(r"\s+", " ", s).strip()


def canonicalize_url(url: str) -> str:
    if not url:
        return ""
    parsed = urlparse(url.strip())
    host = parsed.netloc.lower()
    path = parsed.path.rstrip("/")
    qs = parse_qs(parsed.query)

    # Normalize YouTube variants -> https://www.youtube.com/watch?v=<id>
    if host in ("youtu.be", "www.youtu.be"):
        vid = path.lstrip("/").split("/")[0]
        if vid:
            return f"https://www.youtube.com/watch?v={vid}"
    if "youtube.com" in host:
        if path == "/watch" and "v" in qs and qs["v"]:
            return f"https://www.youtube.com/watch?v={qs['v'][0]}"
        if path.startswith("/shorts/") or path.startswith("/embed/"):
            vid = path.split("/")[2] if len(path.split("/")) > 2 else ""
            if vid:
                return f"https://www.youtube.com/watch?v={vid}"

    # Strip common tracking params
    drop_keys = {"utm_source", "utm_medium", "utm_campaign", "utm_term", "utm_content", "si", "feature", "t"}
    kept = {k: v[0] for k, v in sorted(qs.items()) if k not in drop_keys and v}
    new_query = urlencode(kept)
    scheme = parsed.scheme.lower() or "https"
    return urlunparse((scheme, host, path, "", new_query, ""))


def sha256_file(path: Path, chunk_size: int = 1024 * 1024) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        while True:
            chunk = f.read(chunk_size)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


SCHEMA_SQL = """
PRAGMA journal_mode=WAL;
PRAGMA foreign_keys=ON;

CREATE TABLE IF NOT EXISTS candidates (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    platform TEXT NOT NULL,
    source_id TEXT NOT NULL,
    canonical_url TEXT NOT NULL,
    raw_url TEXT NOT NULL,
    title TEXT NOT NULL,
    title_norm TEXT NOT NULL,
    channel TEXT DEFAULT '',
    category_en TEXT DEFAULT '',
    subcategory_en TEXT DEFAULT '',
    duration_sec REAL,
    width INTEGER,
    height INTEGER,
    codec TEXT DEFAULT '',
    license TEXT DEFAULT '',
    published_at TEXT DEFAULT '',
    has_en_captions INTEGER DEFAULT 0,
    caption_type TEXT DEFAULT 'unknown',
    status TEXT NOT NULL DEFAULT 'discovered',
    screen_score REAL DEFAULT 0.0,
    wpm REAL,
    transcript_word_count INTEGER,
    transcript_snippet TEXT DEFAULT '',
    reject_reason TEXT DEFAULT '',
    warnings_json TEXT DEFAULT '[]',
    local_video_path TEXT DEFAULT '',
    local_sub_path TEXT DEFAULT '',
    file_sha256 TEXT DEFAULT '',
    prefilter_json TEXT DEFAULT '{}',
    extra_json TEXT DEFAULT '{}',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE(platform, source_id),
    UNIQUE(canonical_url)
);

CREATE INDEX IF NOT EXISTS idx_candidates_status ON candidates(status);
CREATE INDEX IF NOT EXISTS idx_candidates_cat ON candidates(category_en, subcategory_en);
CREATE INDEX IF NOT EXISTS idx_candidates_title_norm ON candidates(title_norm);
CREATE INDEX IF NOT EXISTS idx_candidates_sha256 ON candidates(file_sha256);

CREATE TABLE IF NOT EXISTS external_history (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    fingerprint_type TEXT NOT NULL,
    fingerprint_value TEXT NOT NULL,
    platform TEXT DEFAULT '',
    origin_status TEXT DEFAULT '',
    origin_category TEXT DEFAULT '',
    origin_note TEXT DEFAULT '',
    imported_at TEXT NOT NULL,
    UNIQUE(fingerprint_type, fingerprint_value)
);

CREATE INDEX IF NOT EXISTS idx_ext_fp ON external_history(fingerprint_type, fingerprint_value);

CREATE TABLE IF NOT EXISTS crawl_runs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    stage TEXT NOT NULL,
    source TEXT DEFAULT '',
    category_en TEXT DEFAULT '',
    subcategory_en TEXT DEFAULT '',
    query TEXT DEFAULT '',
    inserted_count INTEGER DEFAULT 0,
    dup_skipped_count INTEGER DEFAULT 0,
    rejected_count INTEGER DEFAULT 0,
    notes TEXT DEFAULT '',
    created_at TEXT NOT NULL
);
"""


class SourcingDB:
    def __init__(self, db_path: Path):
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(str(self.db_path))
        self.conn.row_factory = sqlite3.Row
        self.init_schema()

    def close(self) -> None:
        self.conn.close()

    def init_schema(self) -> None:
        self.conn.executescript(SCHEMA_SQL)
        self.conn.commit()

    def check_duplicate(
        self,
        platform: str,
        source_id: str,
        canonical_url: str,
        title_norm: str,
        file_sha256: str = "",
    ) -> tuple[bool, str]:
        """4-layer dedup check against candidates + imported external_history."""
        cur = self.conn.cursor()

        # Layer 1: Exact platform + source_id
        row = cur.execute(
            "SELECT id, status FROM candidates WHERE platform=? AND source_id=?",
            (platform, source_id),
        ).fetchone()
        if row:
            return True, f"dup_platform_id(candidate_id={row['id']},status={row['status']})"

        # Layer 2: Canonical URL
        if canonical_url:
            row = cur.execute(
                "SELECT id, platform, status FROM candidates WHERE canonical_url=?",
                (canonical_url,),
            ).fetchone()
            if row:
                return True, f"dup_canonical_url(candidate_id={row['id']},platform={row['platform']})"

        # Layer 3: Cross-platform normalized title exact match (avoid re-uploads)
        if title_norm and len(title_norm) >= 12:
            row = cur.execute(
                "SELECT id, platform, status FROM candidates WHERE title_norm=?",
                (title_norm,),
            ).fetchone()
            if row:
                return True, f"dup_title_cross_platform(candidate_id={row['id']},platform={row['platform']})"

        # Layer 4: File SHA-256 content hash
        if file_sha256:
            row = cur.execute(
                "SELECT id, platform, title FROM candidates WHERE file_sha256=?",
                (file_sha256,),
            ).fetchone()
            if row:
                return True, f"dup_file_sha256(candidate_id={row['id']},platform={row['platform']})"

        # External production history check (prevent re-crawling already authored OR already rejected videos)
        ext_checks = [
            ("source_id", f"{platform}:{source_id}"),
            ("raw_source_id", source_id),
        ]
        if canonical_url:
            ext_checks.append(("url", canonical_url))
        if title_norm and len(title_norm) >= 10:
            ext_checks.append(("title_norm", title_norm))
        if file_sha256:
            ext_checks.append(("sha256", file_sha256))

        for fp_type, fp_val in ext_checks:
            if not fp_val:
                continue
            erow = cur.execute(
                "SELECT origin_status, origin_note FROM external_history WHERE fingerprint_type=? AND fingerprint_value=?",
                (fp_type, fp_val),
            ).fetchone()
            if erow:
                return True, f"dup_external_history({fp_type},status={erow['origin_status']})"

        return False, ""

    def register_candidate(self, cand: dict[str, Any]) -> tuple[bool, int | None, str]:
        """Insert a candidate if it passes all 4 dedup layers."""
        platform = str(cand["platform"]).strip()
        source_id = str(cand["source_id"]).strip()
        raw_url = str(cand.get("raw_url") or cand.get("url") or "").strip()
        canon_url = canonicalize_url(raw_url) or f"{platform}://{source_id}"
        title = str(cand.get("title") or "").strip()
        title_norm = normalize_title(title)
        sha = str(cand.get("file_sha256") or "").strip()

        is_dup, reason = self.check_duplicate(platform, source_id, canon_url, title_norm, sha)
        if is_dup:
            return False, None, reason

        now = utc_now()
        cur = self.conn.execute(
            """
            INSERT INTO candidates (
                platform, source_id, canonical_url, raw_url, title, title_norm,
                channel, category_en, subcategory_en, duration_sec, width, height,
                codec, license, published_at, has_en_captions, caption_type,
                status, screen_score, warnings_json, extra_json, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                platform,
                source_id,
                canon_url,
                raw_url,
                title,
                title_norm,
                str(cand.get("channel") or ""),
                str(cand.get("category_en") or ""),
                str(cand.get("subcategory_en") or ""),
                cand.get("duration_sec"),
                cand.get("width"),
                cand.get("height"),
                str(cand.get("codec") or ""),
                str(cand.get("license") or ""),
                str(cand.get("published_at") or ""),
                1 if cand.get("has_en_captions") else 0,
                str(cand.get("caption_type") or "unknown"),
                str(cand.get("status") or "discovered"),
                float(cand.get("screen_score") or 0.0),
                json.dumps(cand.get("warnings") or [], ensure_ascii=False),
                json.dumps(cand.get("extra") or {}, ensure_ascii=False),
                now,
                now,
            ),
        )
        self.conn.commit()
        return True, int(cur.lastrowid), "inserted"

    def update_candidate(self, cand_id: int, fields: dict[str, Any]) -> None:
        if not fields:
            return
        fields = dict(fields)
        fields["updated_at"] = utc_now()
        cols = ", ".join(f"{k}=?" for k in fields.keys())
        vals = list(fields.values()) + [cand_id]
        self.conn.execute(f"UPDATE candidates SET {cols} WHERE id=?", vals)
        self.conn.commit()

    def register_file_sha256(self, cand_id: int, file_path: Path) -> tuple[bool, str, str]:
        """Compute SHA-256 of downloaded file and verify no binary duplicate exists."""
        digest = sha256_file(file_path)
        row = self.conn.execute(
            "SELECT id, platform, title FROM candidates WHERE file_sha256=? AND id!=?",
            (digest, cand_id),
        ).fetchone()
        if row:
            self.update_candidate(
                cand_id,
                {
                    "file_sha256": digest,
                    "status": "prefilter_reject",
                    "reject_reason": f"DUP_FILE_SHA256(existing_id={row['id']})",
                },
            )
            return False, digest, f"dup_file_sha256(existing_id={row['id']})"

        erow = self.conn.execute(
            "SELECT origin_status FROM external_history WHERE fingerprint_type='sha256' AND fingerprint_value=?",
            (digest,),
        ).fetchone()
        if erow:
            self.update_candidate(
                cand_id,
                {
                    "file_sha256": digest,
                    "status": "prefilter_reject",
                    "reject_reason": f"DUP_EXTERNAL_SHA256(status={erow['origin_status']})",
                },
            )
            return False, digest, f"dup_external_sha256(status={erow['origin_status']})"

        self.update_candidate(cand_id, {"file_sha256": digest})
        return True, digest, "unique"

    def fetch_candidates(
        self,
        statuses: list[str] | None = None,
        platform: str | None = None,
        category_en: str | None = None,
        subcategory_en: str | None = None,
        limit: int | None = None,
        order_by: str = "screen_score DESC, id ASC",
    ) -> list[dict[str, Any]]:
        where = []
        params: list[Any] = []
        if statuses:
            qs = ",".join("?" for _ in statuses)
            where.append(f"status IN ({qs})")
            params.extend(statuses)
        if platform and platform != "all":
            where.append("platform=?")
            params.append(platform)
        if category_en:
            where.append("category_en=?")
            params.append(category_en)
        if subcategory_en:
            where.append("subcategory_en=?")
            params.append(subcategory_en)
        sql = "SELECT * FROM candidates"
        if where:
            sql += " WHERE " + " AND ".join(where)
        sql += f" ORDER BY {order_by}"
        if limit:
            sql += f" LIMIT {int(limit)}"
        rows = self.conn.execute(sql, params).fetchall()
        return [dict(r) for r in rows]

    def import_master_registry_csv(self, csv_path: Path) -> dict[str, int]:
        """Import existing vqa_master_registry.csv fingerprints to prevent re-crawling used/rejected videos."""
        inserted = 0
        rows_read = 0
        now = utc_now()

        def _add_fp(fp_type: str, fp_val: str, platform: str, status: str, cat: str, note: str) -> None:
            nonlocal inserted
            if not fp_val:
                return
            cur = self.conn.execute(
                """
                INSERT OR IGNORE INTO external_history
                (fingerprint_type, fingerprint_value, platform, origin_status, origin_category, origin_note, imported_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (fp_type, fp_val, platform, status, cat, note[:300], now),
            )
            inserted += cur.rowcount

        with csv_path.open("r", encoding="utf-8-sig", newline="") as f:
            for row in csv.DictReader(f):
                rows_read += 1
                name = str(row.get("视频/题包名称") or row.get("filename") or "").strip()
                status = str(row.get("当前状态") or row.get("status") or "").strip()
                cat = str(row.get("分类") or row.get("category") or "").strip()
                note = str(row.get("备注/异常") or row.get("note") or "").strip()
                sha = str(row.get("文件SHA256") or row.get("sha256") or "").strip().lower()

                if sha and len(sha) >= 32:
                    _add_fp("sha256", sha, "", status, cat, note)

                # Extract platform-specific IDs from legacy filenames (youtube_xxx, peertube_uuid, pbs_123, nasa_svs_123, dailymotion_xxx)
                low = name.lower()
                m_yt = re.search(r"youtube_([a-zA-Z0-9_-]{11})", name)
                if m_yt:
                    yt_id = m_yt.group(1)
                    _add_fp("source_id", f"youtube:{yt_id}", "youtube", status, cat, note)
                    _add_fp("raw_source_id", yt_id, "youtube", status, cat, note)
                    _add_fp("url", f"https://www.youtube.com/watch?v={yt_id}", "youtube", status, cat, note)

                m_pt = re.search(r"peertube_([0-9a-f-]{36})", low)
                if m_pt:
                    pt_id = m_pt.group(1)
                    _add_fp("source_id", f"peertube:{pt_id}", "peertube", status, cat, note)
                    _add_fp("raw_source_id", pt_id, "peertube", status, cat, note)

                m_pbs = re.search(r"pbs_(\d+)", low)
                if m_pbs:
                    pbs_id = m_pbs.group(1)
                    _add_fp("source_id", f"pbs:{pbs_id}", "pbs", status, cat, note)
                    _add_fp("raw_source_id", pbs_id, "pbs", status, cat, note)

                m_nasa = re.search(r"nasa_svs_(\d+)", low)
                if m_nasa:
                    nid = m_nasa.group(1)
                    _add_fp("source_id", f"nasa_svs:{nid}", "nasa_svs", status, cat, note)
                    _add_fp("raw_source_id", nid, "nasa_svs", status, cat, note)

                tnorm = normalize_title(name)
                if tnorm and len(tnorm) >= 12 and not tnorm.startswith(("reviewer ", "youtube ", "peertube ", "pbs ")):
                    _add_fp("title_norm", tnorm, "", status, cat, note)

        self.conn.commit()
        return {"rows_read": rows_read, "fingerprints_added": inserted}

    def log_run(
        self,
        stage: str,
        source: str = "",
        category_en: str = "",
        subcategory_en: str = "",
        query: str = "",
        inserted: int = 0,
        dup_skipped: int = 0,
        rejected: int = 0,
        notes: str = "",
    ) -> None:
        self.conn.execute(
            """
            INSERT INTO crawl_runs
            (stage, source, category_en, subcategory_en, query, inserted_count, dup_skipped_count, rejected_count, notes, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (stage, source, category_en, subcategory_en, query, inserted, dup_skipped, rejected, notes, utc_now()),
        )
        self.conn.commit()

    def summary_stats(self) -> dict[str, Any]:
        by_status = {
            r["status"]: r["cnt"]
            for r in self.conn.execute("SELECT status, COUNT(*) AS cnt FROM candidates GROUP BY status")
        }
        by_platform = {
            r["platform"]: r["cnt"]
            for r in self.conn.execute("SELECT platform, COUNT(*) AS cnt FROM candidates GROUP BY platform")
        }
        by_cat = [
            dict(r)
            for r in self.conn.execute(
                """
                SELECT category_en,
                       COUNT(*) AS total,
                       SUM(CASE WHEN status IN ('approved_for_download','downloaded','prefilter_pass','exported') THEN 1 ELSE 0 END) AS approved_plus,
                       SUM(CASE WHEN status IN ('prefilter_pass','exported') THEN 1 ELSE 0 END) AS prefilter_pass
                FROM candidates
                GROUP BY category_en
                ORDER BY total DESC
                """
            )
        ]
        ext_cnt = self.conn.execute("SELECT COUNT(*) AS cnt FROM external_history").fetchone()["cnt"]
        return {
            "total_candidates": sum(by_status.values()),
            "external_history_fingerprints": ext_cnt,
            "by_status": by_status,
            "by_platform": by_platform,
            "by_category": by_cat,
        }
