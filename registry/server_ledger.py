#!/usr/bin/env python3
"""Server-local VideoQA master & project-level status registry.

Generates:
  - Master table (root):     <VQA_ROOT>/vqa_master_registry.csv
  - Authoring sub-table:     <VQA_ROOT>/authoring/authoring_registry.csv
                             (symlinked into VideoQA_同事交接_20261127/authoring_registry.csv)
  - Validation sub-table:    <VQA_ROOT>/VideoQA_Validation_Workflow/validation_registry.csv
  - Backing SQLite database: <VQA_ROOT>/registry/vqa_server_ledger.db

Strictly read-only against <VQA_ROOT>/registry/vqa_registry.db (owned by vqa-notifier.service)
and <VQA_ROOT>/VideoQA_Validation_Workflow/jobs/*/job.json.
Preserves manual overrides (owner, note, manual_status) across re-syncs.
"""
import argparse
import csv
import datetime
import hashlib
import json
import os
import re
import sqlite3
import zipfile
from pathlib import Path

CN_TZ = datetime.timezone(datetime.timedelta(hours=8))

ROOT_DIR = Path(os.environ.get("VQA_ROOT") or Path(__file__).resolve().parent.parent).resolve()
AUTHORING_DIR = ROOT_DIR / "authoring"
AUTHORING_PROJECT_DIR = AUTHORING_DIR / "VideoQA_同事交接_20261127"
AUTHORING_CATALOG_DB = AUTHORING_PROJECT_DIR / "workflow" / "shared" / "catalog.sqlite"
AUTHORING_RESULTS_DIR = AUTHORING_PROJECT_DIR / "results_for_review"
CLEAN83_STATE_FILE = AUTHORING_DIR / "logs" / "clean83_state.json"
CLEAN83_MANIFEST_FILE = Path(os.environ.get("CLEAN83_MANIFEST_FILE") or (AUTHORING_DIR / "work_videos" / "reauthor_batch" / "manifest.json"))
QC_UPLOADS_DIR = ROOT_DIR / "qc_uploads"
VALIDATION_DIR = ROOT_DIR / "VideoQA_Validation_Workflow"
VALIDATION_JOBS_DIR = VALIDATION_DIR / "jobs"
EXISTING_VAL_DB = ROOT_DIR / "registry" / "vqa_registry.db"

LEDGER_DB = ROOT_DIR / "registry" / "vqa_server_ledger.db"
MASTER_CSV = ROOT_DIR / "vqa_master_registry.csv"
AUTHORING_CSV = AUTHORING_DIR / "authoring_registry.csv"
AUTHORING_PROJECT_CSV_LINK = AUTHORING_PROJECT_DIR / "authoring_registry.csv"
VALIDATION_CSV = VALIDATION_DIR / "validation_registry.csv"

VIDEO_EXTS = {".mp4", ".mkv", ".mov", ".webm", ".avi", ".m4v"}
IGNORED_AUTHORING_ZIPS = {"VideoQA_同事交接_20261127.zip"}
IGNORED_QC_ZIPS = {"人工审核包汇总.zip"}


def now_cn() -> str:
    return datetime.datetime.now(CN_TZ).strftime("%Y-%m-%d %H:%M:%S")


def decode_zip_name(info: zipfile.ZipInfo) -> str:
    fn = info.filename
    if not (info.flag_bits & 0x800):
        for enc in ("utf-8", "gb18030"):
            try:
                return fn.encode("cp437").decode(enc)
            except Exception:
                pass
    return fn


def infer_authoring_category(batch_name: str, inner_path: str = "") -> str:
    text = f"{batch_name} {inner_path}"
    for cn, en in [
        ("科技与科学", "科技与科学 (Tech & Science)"),
        ("体育", "体育 (Sports)"),
        ("文化与政治", "文化与政治 (Culture & Politics)"),
        ("日常生活", "日常生活 (Daily Life)"),
        ("音乐", "音乐 (Music)"),
        ("影视", "影视 (Film & TV)"),
        ("表演", "表演 (Performance)"),
        ("游戏", "游戏 (Games)"),
    ]:
        if cn in text:
            return en
    return "未分类"


def parse_reviewer_zip_name(filename: str):
    stem = Path(filename).stem
    m = re.match(r"^(?:reviewer|review)[-_](.+?)[-_](\d+)$", stem)
    if m:
        return m.group(1), m.group(2)
    m2 = re.match(r"^(?:reviewer|review)[-_]([^-_]+)[-_](.+)$", stem)
    if m2:
        return m2.group(1), m2.group(2)
    return "", stem


def extract_inner_video_id(inner: str) -> str:
    parts = Path(inner).parts[:-1]
    for part in reversed(parts):
        if re.fullmatch(r"\d{3,6}", part):
            return part
    return ""


def map_clean83_status(st: str) -> str:
    s = (st or "").strip().lower()
    if s == "rejected":
        return "已拒片"
    if s in (
        "verified_ready_for_astra",
        "verified_ready_for_dual_model",
        "verified",
        "produced",
        "done",
        "completed",
        "pass",
    ):
        return "待人工审核"
    if s in ("running", "in_progress", "processing", "reserved", "authoring", "verifying"):
        return "出题中"
    if s in ("queued", "pending", "waiting", "todo", ""):
        return "待出题"
    if s in ("verify_failed", "failed", "error"):
        return "出题验收未过(待修)"
    return f"出题状态:{st}"


def connect(db_path: Path = LEDGER_DB) -> sqlite3.Connection:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_path), timeout=10.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL;")
    conn.execute("PRAGMA synchronous=NORMAL;")
    conn.execute("PRAGMA busy_timeout=5000;")
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS file_hash_cache (
            file_path TEXT PRIMARY KEY,
            size_bytes INTEGER NOT NULL,
            mtime_ns INTEGER NOT NULL,
            sha256 TEXT NOT NULL,
            updated_at TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS authoring_items (
            item_key TEXT PRIMARY KEY,
            batch_name TEXT NOT NULL,
            category TEXT NOT NULL,
            video_name TEXT NOT NULL,
            video_id TEXT DEFAULT '',
            size_mb REAL DEFAULT 0,
            auto_status TEXT NOT NULL,
            manual_status TEXT DEFAULT '',
            owner TEXT DEFAULT '',
            note TEXT DEFAULT '',
            job_path TEXT DEFAULT '',
            source_path TEXT NOT NULL,
            first_seen_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS validation_items (
            item_key TEXT PRIMARY KEY,
            package_name TEXT NOT NULL,
            category TEXT DEFAULT '',
            video_id TEXT DEFAULT '',
            batch_group TEXT DEFAULT '',
            size_mb REAL DEFAULT 0,
            file_sha256 TEXT DEFAULT '',
            auto_status TEXT NOT NULL,
            manual_status TEXT DEFAULT '',
            validation_outcome TEXT DEFAULT '',
            argon_rounds INTEGER DEFAULT 0,
            carbon_rounds INTEGER DEFAULT 0,
            neon_rounds INTEGER DEFAULT 0,
            review_rows INTEGER,
            feishu_sent INTEGER DEFAULT 0,
            job_id TEXT DEFAULT '',
            result_file TEXT DEFAULT '',
            error_summary TEXT DEFAULT '',
            owner TEXT DEFAULT '',
            note TEXT DEFAULT '',
            source_path TEXT NOT NULL,
            first_seen_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        );
        """
    )
    return conn


def cached_sha256(conn: sqlite3.Connection, path: Path) -> str:
    st = path.stat()
    row = conn.execute(
        "SELECT size_bytes, mtime_ns, sha256 FROM file_hash_cache WHERE file_path = ?",
        (str(path),),
    ).fetchone()
    if row and row["size_bytes"] == st.st_size and row["mtime_ns"] == st.st_mtime_ns:
        return row["sha256"]
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    digest = h.hexdigest()
    conn.execute(
        """
        INSERT INTO file_hash_cache(file_path, size_bytes, mtime_ns, sha256, updated_at)
        VALUES (?, ?, ?, ?, ?)
        ON CONFLICT(file_path) DO UPDATE SET
            size_bytes=excluded.size_bytes,
            mtime_ns=excluded.mtime_ns,
            sha256=excluded.sha256,
            updated_at=excluded.updated_at
        """,
        (str(path), st.st_size, st.st_mtime_ns, digest, now_cn()),
    )
    return digest


def load_existing_validation_db() -> tuple[dict, dict, dict]:
    by_sha = {}
    by_name = {}
    by_job_id = {}
    if not EXISTING_VAL_DB.exists():
        return by_sha, by_name, by_job_id
    con = sqlite3.connect(f"file:{EXISTING_VAL_DB}?mode=ro", uri=True)
    con.row_factory = sqlite3.Row
    try:
        for r in con.execute("SELECT * FROM packages").fetchall():
            d = dict(r)
            if d.get("input_sha256"):
                by_sha[d["input_sha256"]] = d
            if d.get("input_filename"):
                by_name[d["input_filename"]] = d
            if d.get("job_id"):
                by_job_id[d["job_id"]] = d
    finally:
        con.close()
    return by_sha, by_name, by_job_id


def load_authoring_catalog_states() -> dict:
    """Read authoring catalog.sqlite (if present) for produced/reserved/rejected states."""
    states = {}
    if not AUTHORING_CATALOG_DB.exists():
        return states
    con = sqlite3.connect(f"file:{AUTHORING_CATALOG_DB}?mode=ro", uri=True)
    con.row_factory = sqlite3.Row
    try:
        for r in con.execute(
            "SELECT id, source_key, category, state, payload, reason FROM candidates"
        ).fetchall():
            d = dict(r)
            try:
                payload = json.loads(d.get("payload") or "{}")
            except Exception:
                payload = {}
            title = payload.get("title") or ""
            if title:
                states[title.lower()] = d
            if d.get("source_key"):
                sk = d["source_key"].lower()
                states[sk] = d
                states[Path(sk).name] = d
                states[Path(sk).stem] = d
    except Exception:
        pass
    finally:
        con.close()
    return states


def load_results_for_review() -> dict[str, str]:
    """Map video_id -> reviewer_*.zip filename under results_for_review."""
    by_vid: dict[str, str] = {}
    if not AUTHORING_RESULTS_DIR.is_dir():
        return by_vid
    for p in sorted(AUTHORING_RESULTS_DIR.glob("*.zip")):
        if not p.is_file() or p.name.startswith("."):
            continue
        cat, code = parse_reviewer_zip_name(p.name)
        if cat and code:
            by_vid[code] = p.name
    return by_vid


def load_clean83_state() -> tuple[dict, dict, bool]:
    if not CLEAN83_STATE_FILE.is_file():
        return {}, {}, False
    try:
        data = json.loads(CLEAN83_STATE_FILE.read_text(encoding="utf-8"))
        items = data.get("items") if isinstance(data.get("items"), dict) else {}
        film3 = data.get("film3") if isinstance(data.get("film3"), dict) else {}
        return items, film3, True
    except Exception:
        return {}, {}, False


def load_clean83_manifest() -> tuple[dict, dict, list[dict]]:
    by_fn = {}
    by_id = {}
    videos = []
    if not CLEAN83_MANIFEST_FILE.is_file():
        return by_fn, by_id, videos
    try:
        data = json.loads(CLEAN83_MANIFEST_FILE.read_text(encoding="utf-8"))
        for v in data.get("videos") or []:
            if not isinstance(v, dict):
                continue
            videos.append(v)
            if v.get("filename"):
                by_fn[v["filename"]] = v
            if v.get("id"):
                by_id[str(v["id"])] = v
    except Exception:
        pass
    return by_fn, by_id, videos


def map_val_state(st: str, is_running: bool = False) -> str:
    if st == "ready":
        return "已交付(ready)"
    if st == "result_pass":
        return "测试通过(待人工裁决)"
    if st == "result_fail":
        return "测试未通过(过易)"
    if st == "blocked":
        return "测试阻塞(需处理)"
    if st == "partial":
        return "测试暂停(partial)"
    if st in ("prepared", "received"):
        return "测试进行中" if is_running else "已准备待跑"
    return f"测试状态:{st}"


def validation_job_rank(jrec: dict) -> tuple[int, str]:
    st = jrec.get("state") or ""
    is_running = bool(jrec.get("is_running"))
    if st == "ready":
        prio = 70
    elif st == "result_pass":
        prio = 60
    elif st in ("prepared", "received") and is_running:
        prio = 50
    elif st == "partial":
        prio = 40
    elif st in ("prepared", "received"):
        prio = 30
    elif st == "blocked":
        prio = 20
    elif st == "result_fail":
        prio = 10
    else:
        prio = 0
    return (prio, jrec.get("job_id") or "")


def load_validation_jobs(reg_by_job_id: dict) -> tuple[dict, dict, list[dict]]:
    """Scan <VQA_ROOT>/VideoQA_Validation_Workflow/jobs/*/job.json in real time."""
    by_sha: dict[str, dict] = {}
    by_name: dict[str, dict] = {}
    all_jobs: list[dict] = []

    if not VALIDATION_JOBS_DIR.is_dir():
        return by_sha, by_name, all_jobs

    for jf in sorted(VALIDATION_JOBS_DIR.glob("*/job.json")):
        try:
            d = json.loads(jf.read_text(encoding="utf-8"))
        except Exception:
            continue
        if not isinstance(d, dict):
            continue

        job_dir = jf.parent
        job_id = str(d.get("id") or job_dir.name)
        state = str(d.get("state") or d.get("status") or "").strip()
        input_sha = str(d.get("input_sha256") or "").strip()
        input_fn = str(d.get("input_filename") or "").strip()
        run_rel = str(d.get("run_directory") or "run").strip() or "run"
        run_dir = job_dir / run_rel

        is_running = any(
            p.exists()
            for p in (
                job_dir / ".validation.lock",
                job_dir / ".lock",
                run_dir / ".validation.lock",
                run_dir / ".lock",
            )
        )

        argon = carbon = neon = 0
        summary_video_id = ""
        summary_auto_gate = ""
        res_root = run_dir / "results"
        if res_root.is_dir():
            for sp in sorted(res_root.glob("*/summary.json")):
                try:
                    sdata = json.loads(sp.read_text(encoding="utf-8"))
                except Exception:
                    continue
                if isinstance(sdata, dict):
                    if not summary_video_id:
                        summary_video_id = str(sdata.get("video_id") or "")
                    if not summary_auto_gate:
                        summary_auto_gate = str(sdata.get("auto_gate") or "")
                    for m in sdata.get("models") or []:
                        if not isinstance(m, dict):
                            continue
                        mname = str(m.get("model") or "").lower()
                        auto_info = m.get("auto") if isinstance(m.get("auto"), dict) else {}
                        completed = int(auto_info.get("completed_rounds") or 0)
                        if "argon" in mname:
                            argon = max(argon, completed)
                        elif "carbon" in mname:
                            carbon = max(carbon, completed)
                        elif "neon" in mname:
                            neon = max(neon, completed)
                break

        ro = d.get("result_outcome") if isinstance(d.get("result_outcome"), dict) else {}
        aro = ro.get("automatic_round_outcomes") if isinstance(ro.get("automatic_round_outcomes"), dict) else {}
        for mname, outcomes in aro.items():
            if not isinstance(outcomes, list):
                continue
            mn = str(mname).lower()
            cnt = len(outcomes)
            if "argon" in mn:
                argon = max(argon, cnt)
            elif "carbon" in mn:
                carbon = max(carbon, cnt)
            elif "neon" in mn:
                neon = max(neon, cnt)

        outcome = str(ro.get("status") or "").strip()
        if not outcome and state in ("result_pass", "result_fail", "ready"):
            outcome = summary_auto_gate or ("pass" if state == "result_pass" else ("fail" if state == "result_fail" else ""))

        review_rows = d.get("review_rows")
        if review_rows is not None:
            try:
                review_rows = int(review_rows)
            except Exception:
                review_rows = None

        result_file = str(d.get("result_output") or d.get("output") or "").strip()
        reg_rec = reg_by_job_id.get(job_id) or {}
        feishu_sent = int(reg_rec.get("feishu_sent") or 0)
        if reg_rec.get("friendly_filename") and reg_rec.get("state") == state:
            result_file = str(reg_rec["friendly_filename"])

        error_summary = str(d.get("error") or "").strip()[:500]
        video_id = str(ro.get("video_id") or summary_video_id or "").strip()
        cat, parsed_code = parse_reviewer_zip_name(input_fn) if input_fn else ("", "")

        rec = {
            "job_id": job_id,
            "state": state,
            "is_running": is_running,
            "auto_status": map_val_state(state, is_running=is_running),
            "input_sha256": input_sha,
            "input_filename": input_fn,
            "category": cat or str(reg_rec.get("category") or ""),
            "video_id": parsed_code if (cat and parsed_code) else (video_id or parsed_code),
            "outcome": outcome,
            "argon_rounds": argon,
            "carbon_rounds": carbon,
            "neon_rounds": neon,
            "review_rows": review_rows,
            "feishu_sent": feishu_sent,
            "result_file": result_file,
            "error_summary": error_summary,
            "source_path": str(job_dir),
        }
        all_jobs.append(rec)

        if input_sha:
            prev = by_sha.get(input_sha)
            if prev is None or validation_job_rank(rec) > validation_job_rank(prev):
                by_sha[input_sha] = rec
        if input_fn:
            prev = by_name.get(input_fn)
            if prev is None or validation_job_rank(rec) > validation_job_rank(prev):
                by_name[input_fn] = rec

    return by_sha, by_name, all_jobs


def upsert_authoring(conn, rec: dict, ts: str):
    existing = conn.execute(
        "SELECT first_seen_at, manual_status, owner, note, video_id FROM authoring_items WHERE item_key = ?",
        (rec["item_key"],),
    ).fetchone()
    first_seen = existing["first_seen_at"] if existing else ts
    manual_status = existing["manual_status"] if existing else ""
    owner = existing["owner"] if existing else ""
    note = existing["note"] if (existing and existing["note"]) else rec.get("default_note", "")
    video_id = existing["video_id"] if (existing and existing["video_id"]) else rec.get("video_id", "")
    conn.execute(
        """
        INSERT INTO authoring_items(
            item_key, batch_name, category, video_name, video_id, size_mb,
            auto_status, manual_status, owner, note, job_path, source_path,
            first_seen_at, updated_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(item_key) DO UPDATE SET
            batch_name=excluded.batch_name,
            category=excluded.category,
            video_name=excluded.video_name,
            video_id=excluded.video_id,
            size_mb=excluded.size_mb,
            auto_status=excluded.auto_status,
            note=CASE WHEN authoring_items.note != '' THEN authoring_items.note ELSE excluded.note END,
            job_path=excluded.job_path,
            source_path=excluded.source_path,
            updated_at=excluded.updated_at
        """,
        (
            rec["item_key"], rec["batch_name"], rec["category"], rec["video_name"], video_id,
            round(rec["size_mb"], 2), rec["auto_status"], manual_status, owner, note,
            rec.get("job_path", ""), rec["source_path"], first_seen, ts,
        ),
    )


def upsert_validation(conn, rec: dict, ts: str):
    existing = conn.execute(
        "SELECT first_seen_at, manual_status, owner, note FROM validation_items WHERE item_key = ?",
        (rec["item_key"],),
    ).fetchone()
    first_seen = existing["first_seen_at"] if existing else ts
    manual_status = existing["manual_status"] if existing else ""
    owner = existing["owner"] if existing else ""
    note = existing["note"] if (existing and existing["note"]) else rec.get("default_note", "")
    conn.execute(
        """
        INSERT INTO validation_items(
            item_key, package_name, category, video_id, batch_group, size_mb, file_sha256,
            auto_status, manual_status, validation_outcome,
            argon_rounds, carbon_rounds, neon_rounds, review_rows, feishu_sent,
            job_id, result_file, error_summary, owner, note, source_path,
            first_seen_at, updated_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(item_key) DO UPDATE SET
            package_name=excluded.package_name,
            category=excluded.category,
            video_id=excluded.video_id,
            batch_group=excluded.batch_group,
            size_mb=excluded.size_mb,
            file_sha256=excluded.file_sha256,
            auto_status=excluded.auto_status,
            validation_outcome=excluded.validation_outcome,
            argon_rounds=excluded.argon_rounds,
            carbon_rounds=excluded.carbon_rounds,
            neon_rounds=excluded.neon_rounds,
            review_rows=excluded.review_rows,
            feishu_sent=excluded.feishu_sent,
            job_id=excluded.job_id,
            result_file=excluded.result_file,
            error_summary=excluded.error_summary,
            source_path=excluded.source_path,
            updated_at=excluded.updated_at
        """,
        (
            rec["item_key"], rec["package_name"], rec["category"], rec["video_id"],
            rec["batch_group"], round(rec["size_mb"], 2), rec["file_sha256"],
            rec["auto_status"], manual_status, rec["validation_outcome"],
            rec["argon_rounds"], rec["carbon_rounds"], rec["neon_rounds"],
            rec["review_rows"], rec["feishu_sent"], rec["job_id"],
            rec["result_file"], rec["error_summary"], owner, note,
            rec["source_path"], first_seen, ts,
        ),
    )


def sync_all(conn: sqlite3.Connection) -> dict:
    ts = now_cn()
    seen_authoring = set()
    seen_validation = set()

    # --- A. Scan Authoring batches (<VQA_ROOT>/authoring/*.zip + clean83_state.json) ---
    catalog_states = load_authoring_catalog_states()
    review_zips_by_vid = load_results_for_review()
    clean83_items, film3_items, clean83_loaded = load_clean83_state()
    manifest_by_fn, manifest_by_id, manifest_videos = load_clean83_manifest()

    film3_by_stem = {}
    for fvid, frec in film3_items.items():
        if isinstance(frec, dict) and frec.get("filename"):
            film3_by_stem[Path(frec["filename"]).stem.lower()] = (str(fvid), frec)

    existing_authoring_zips = set()
    scanned_valid_zips = set()

    if AUTHORING_DIR.is_dir():
        for p in sorted(AUTHORING_DIR.iterdir()):
            if not p.is_file() or p.name in IGNORED_AUTHORING_ZIPS:
                continue
            if p.name.startswith(".") and p.name.endswith(".PARTIAL"):
                continue
            if p.suffix.lower() == ".zip":
                existing_authoring_zips.add(p.name)
                sz = p.stat().st_size
                partial = AUTHORING_DIR / f".{p.name}.PARTIAL"
                if sz == 0 and partial.exists():
                    psz = partial.stat().st_size
                    key = f"authoring_batch::{p.name}"
                    seen_authoring.add(key)
                    upsert_authoring(conn, {
                        "item_key": key,
                        "batch_name": p.name,
                        "category": infer_authoring_category(p.name),
                        "video_name": f"(压缩包上传中: 已传 {psz/1024/1024:.1f} MB)",
                        "size_mb": psz / 1024 / 1024,
                        "auto_status": "传输中",
                        "source_path": str(p),
                        "default_note": "上传完成后重新执行 sync 自动展开包内视频",
                    }, ts)
                    continue
                if sz == 0:
                    key = f"authoring_batch::{p.name}"
                    seen_authoring.add(key)
                    upsert_authoring(conn, {
                        "item_key": key,
                        "batch_name": p.name,
                        "category": infer_authoring_category(p.name),
                        "video_name": "(空文件占位)",
                        "size_mb": 0.0,
                        "auto_status": "文件异常(0字节)",
                        "source_path": str(p),
                    }, ts)
                    continue
                try:
                    with zipfile.ZipFile(p) as zf:
                        scanned_valid_zips.add(p.name)
                        for info in zf.infolist():
                            if info.is_dir():
                                continue
                            inner = decode_zip_name(info)
                            if Path(inner).suffix.lower() not in VIDEO_EXTS:
                                continue
                            vname = Path(inner).name
                            vstem = Path(vname).stem.lower()
                            vid = extract_inner_video_id(inner)
                            key = f"authoring::{p.name}::{inner}"
                            seen_authoring.add(key)
                            st_label = "待出题(压缩包内)"
                            job_path = ""
                            default_note = ""

                            cat_hit = (
                                catalog_states.get(vname.lower())
                                or catalog_states.get(vstem)
                            )
                            if cat_hit:
                                cs = cat_hit.get("state", "")
                                if cs == "produced":
                                    st_label = "待人工审核"
                                elif cs == "reserved":
                                    st_label = "出题中"
                                elif cs == "rejected":
                                    st_label = "已拒片"

                            f_hit = None
                            if vid and vid in film3_items and isinstance(film3_items[vid], dict):
                                f_hit = (vid, film3_items[vid])
                            elif vstem in film3_by_stem:
                                f_hit = film3_by_stem[vstem]
                            if f_hit:
                                fvid, frec = f_hit
                                vid = vid or fvid
                                st_label = map_clean83_status(frec.get("status", ""))
                                if frec.get("rev_zip"):
                                    job_path = f"results_for_review/{frec['rev_zip']}"
                                    default_note = f"复看出题验收通过: {frec['rev_zip']}"

                            if vid and vid in review_zips_by_vid:
                                rev_zip = review_zips_by_vid[vid]
                                job_path = job_path or f"results_for_review/{rev_zip}"
                                if st_label == "待出题(压缩包内)":
                                    st_label = "待人工审核"
                                if not default_note:
                                    default_note = f"已产出审核包: {rev_zip}"

                            upsert_authoring(conn, {
                                "item_key": key,
                                "batch_name": p.name,
                                "category": infer_authoring_category(p.name, inner),
                                "video_name": vname,
                                "video_id": vid,
                                "size_mb": info.file_size / 1024 / 1024,
                                "auto_status": st_label,
                                "job_path": job_path,
                                "source_path": f"{p}!/{inner}",
                                "default_note": default_note,
                            }, ts)
                except Exception as e:
                    key = f"authoring_batch::{p.name}"
                    seen_authoring.add(key)
                    upsert_authoring(conn, {
                        "item_key": key,
                        "batch_name": p.name,
                        "category": infer_authoring_category(p.name),
                        "video_name": f"(读取压缩包失败: {e})",
                        "size_mb": sz / 1024 / 1024,
                        "auto_status": "压缩包异常",
                        "source_path": str(p),
                    }, ts)

    # --- A2. Scan unpacked re-authoring batch (clean83_state.json + manifest.json) ---
    if clean83_loaded:
        seen_clean83_fns = set()
        seen_clean83_src_ids = set()
        sorted_c83 = sorted(
            clean83_items.items(),
            key=lambda kv: (0, int(kv[0])) if str(kv[0]).isdigit() else (1, str(kv[0])),
        )
        for vid, item in sorted_c83:
            if not isinstance(item, dict):
                continue
            vid_str = str(vid)
            key = f"authoring::clean83::{vid_str}"
            seen_authoring.add(key)

            batch = str(item.get("batch") or "重出")
            src_id = str(item.get("src_id") or "")
            fn = str(item.get("filename") or f"{batch}_{src_id or vid_str}.mp4")
            seen_clean83_fns.add(fn)
            if src_id:
                seen_clean83_src_ids.add(src_id)

            m_rec = manifest_by_fn.get(fn) or manifest_by_id.get(src_id) or {}
            st_raw = str(item.get("status") or "")
            st_label = map_clean83_status(st_raw)
            rev_zip = str(item.get("rev_zip") or "")
            if not rev_zip and vid_str in review_zips_by_vid and st_label == "待人工审核":
                rev_zip = review_zips_by_vid[vid_str]

            if rev_zip:
                job_path = f"results_for_review/{rev_zip}"
            elif (AUTHORING_PROJECT_DIR / "jobs" / vid_str).exists():
                job_path = f"jobs/{vid_str}"
            else:
                job_path = ""

            source_path = str(m_rec.get("path") or CLEAN83_STATE_FILE)
            size_mb = float(item.get("size_mb") or m_rec.get("size_mb") or 0.0)
            cat = infer_authoring_category(str(item.get("zh_cat") or batch), fn)
            reason = str(item.get("reason") or "").strip()
            if reason:
                default_note = reason[:240]
            elif rev_zip:
                default_note = f"clean83验收通过: {rev_zip}"
            elif st_raw.lower() == "verify_failed":
                default_note = "clean83独立验收未过，待返修复检"
            else:
                default_note = ""

            upsert_authoring(conn, {
                "item_key": key,
                "batch_name": f"clean83_{batch}",
                "category": cat,
                "video_name": fn,
                "video_id": vid_str,
                "size_mb": size_mb,
                "auto_status": st_label,
                "job_path": job_path,
                "source_path": source_path,
                "default_note": default_note,
            }, ts)

        # Include any manifest video not yet written into clean83_state.json as 待出题
        for mv in manifest_videos:
            fn = str(mv.get("filename") or "")
            src_id = str(mv.get("id") or "")
            if (fn and fn in seen_clean83_fns) or (src_id and src_id in seen_clean83_src_ids):
                continue
            key = f"authoring::clean83::{src_id or fn}"
            seen_authoring.add(key)
            batch = str(mv.get("batch") or "重出")
            upsert_authoring(conn, {
                "item_key": key,
                "batch_name": f"clean83_{batch}",
                "category": infer_authoring_category(batch, fn),
                "video_name": fn or src_id,
                "video_id": src_id,
                "size_mb": float(mv.get("size_mb") or 0.0),
                "auto_status": "待出题",
                "job_path": "",
                "source_path": str(mv.get("path") or CLEAN83_MANIFEST_FILE),
                "default_note": "clean83清单待入队",
            }, ts)

    # --- A3. Clean up stale authoring rows (deleted source zips & stale placeholders) ---
    for row in conn.execute(
        "SELECT item_key FROM authoring_items WHERE item_key LIKE 'authoring_batch::%' OR item_key LIKE 'authoring::%'"
    ).fetchall():
        ik = row["item_key"]
        if ik in seen_authoring:
            continue
        if ik.startswith("authoring_batch::"):
            conn.execute("DELETE FROM authoring_items WHERE item_key = ?", (ik,))
        elif ik.startswith("authoring::clean83::"):
            if clean83_loaded:
                conn.execute("DELETE FROM authoring_items WHERE item_key = ?", (ik,))
        elif ik.startswith("authoring::"):
            parts = ik.split("::", 2)
            zip_name = parts[1] if len(parts) >= 2 else ""
            if (zip_name not in existing_authoring_zips) or (zip_name in scanned_valid_zips):
                conn.execute("DELETE FROM authoring_items WHERE item_key = ?", (ik,))

    # --- B. Scan Reviewed / Validation Packages (<VQA_ROOT>/qc_uploads + jobs/*/job.json) ---
    reg_by_sha, _, reg_by_job_id = load_existing_validation_db()
    jobs_by_sha, jobs_by_name, all_jobs = load_validation_jobs(reg_by_job_id)

    matched_val_shas = set()
    matched_val_names = set()

    if QC_UPLOADS_DIR.is_dir():
        zip_files = []
        for root, dirs, files in os.walk(QC_UPLOADS_DIR):
            dirs.sort()
            for fn in sorted(files):
                if fn.startswith(".") or not fn.lower().endswith(".zip"):
                    continue
                if fn in IGNORED_QC_ZIPS:
                    continue
                zip_files.append(Path(root) / fn)

        for zp in zip_files:
            rel_dir = zp.parent.relative_to(QC_UPLOADS_DIR)
            batch_group = "qc_uploads根目录" if str(rel_dir) == "." else str(rel_dir)
            cat, code = parse_reviewer_zip_name(zp.name)
            sz = zp.stat().st_size
            partial = zp.parent / f".{zp.name}.PARTIAL"

            if sz == 0 and partial.exists():
                psz = partial.stat().st_size
                key = f"val::{zp.relative_to(ROOT_DIR)}"
                seen_validation.add(key)
                matched_val_names.add(zp.name)
                upsert_validation(conn, {
                    "item_key": key,
                    "package_name": zp.name,
                    "category": cat,
                    "video_id": code,
                    "batch_group": batch_group,
                    "size_mb": psz / 1024 / 1024,
                    "file_sha256": "",
                    "auto_status": "传输中",
                    "validation_outcome": "",
                    "argon_rounds": 0, "carbon_rounds": 0, "neon_rounds": 0,
                    "review_rows": None, "feishu_sent": 0,
                    "job_id": "", "result_file": "", "error_summary": "",
                    "source_path": str(zp),
                    "default_note": f"正在上传(已传 {psz/1024/1024:.1f} MB)",
                }, ts)
                continue

            sha = cached_sha256(conn, zp) if sz > 0 else ""
            jrec = (jobs_by_sha.get(sha) if sha else None) or jobs_by_name.get(zp.name)
            vrec = reg_by_sha.get(sha) if (not jrec and sha) else None

            if sha:
                matched_val_shas.add(sha)
            matched_val_names.add(zp.name)

            if jrec:
                if jrec.get("input_sha256"):
                    matched_val_shas.add(jrec["input_sha256"])
                if jrec.get("input_filename"):
                    matched_val_names.add(jrec["input_filename"])
                auto_status = jrec["auto_status"]
                outcome = jrec["outcome"]
                argon = jrec["argon_rounds"]
                carbon = jrec["carbon_rounds"]
                neon = jrec["neon_rounds"]
                review_rows = jrec["review_rows"]
                feishu = jrec["feishu_sent"]
                job_id = jrec["job_id"]
                result_file = jrec["result_file"]
                err = jrec["error_summary"]
                video_id = code if (cat and code) else (jrec.get("video_id") or code)
                cat = cat or jrec.get("category") or ""
            elif vrec:
                auto_status = map_val_state(vrec["state"])
                outcome = vrec.get("outcome") or ""
                argon = int(vrec.get("argon_rounds") or 0)
                carbon = int(vrec.get("carbon_rounds") or 0)
                neon = int(vrec.get("neon_rounds") or 0)
                review_rows = vrec.get("review_rows")
                feishu = int(vrec.get("feishu_sent") or 0)
                job_id = vrec.get("job_id") or ""
                result_file = vrec.get("friendly_filename") or vrec.get("result_path") or ""
                err = vrec.get("error_summary") or ""
                video_id = vrec.get("video_id") or code
                cat = vrec.get("category") or cat
            else:
                auto_status = "已审查待测试" if sz > 0 else "文件异常(0字节)"
                outcome = ""
                argon = carbon = neon = 0
                review_rows = None
                feishu = 0
                job_id = ""
                result_file = ""
                err = ""
                video_id = code

            key = f"val::{zp.relative_to(ROOT_DIR)}"
            seen_validation.add(key)
            upsert_validation(conn, {
                "item_key": key,
                "package_name": zp.name,
                "category": cat,
                "video_id": video_id,
                "batch_group": batch_group,
                "size_mb": sz / 1024 / 1024,
                "file_sha256": sha,
                "auto_status": auto_status,
                "validation_outcome": outcome,
                "argon_rounds": argon, "carbon_rounds": carbon, "neon_rounds": neon,
                "review_rows": review_rows, "feishu_sent": feishu,
                "job_id": job_id, "result_file": result_file, "error_summary": err,
                "source_path": str(zp),
            }, ts)

    # Emit standalone jobs whose package is no longer in qc_uploads (deduplicated by filename)
    orphan_best_by_key: dict[str, dict] = {}
    for jrec in all_jobs:
        jsha = jrec.get("input_sha256") or ""
        jfn = jrec.get("input_filename") or ""
        if jfn in IGNORED_QC_ZIPS:
            continue
        if (jsha and jsha in matched_val_shas) or (jfn and jfn in matched_val_names):
            continue
        dedup_k = jfn or jsha or jrec["job_id"]
        prev = orphan_best_by_key.get(dedup_k)
        if prev is None or validation_job_rank(jrec) > validation_job_rank(prev):
            orphan_best_by_key[dedup_k] = jrec

    for jrec in orphan_best_by_key.values():
        key = f"val_job::{jrec['job_id']}"
        seen_validation.add(key)
        if jrec.get("input_sha256"):
            matched_val_shas.add(jrec["input_sha256"])
        if jrec.get("input_filename"):
            matched_val_names.add(jrec["input_filename"])
        upsert_validation(conn, {
            "item_key": key,
            "package_name": jrec["input_filename"] or jrec["job_id"],
            "category": jrec["category"],
            "video_id": jrec["video_id"],
            "batch_group": "validation_jobs",
            "size_mb": 0.0,
            "file_sha256": jrec["input_sha256"],
            "auto_status": jrec["auto_status"],
            "validation_outcome": jrec["outcome"],
            "argon_rounds": jrec["argon_rounds"],
            "carbon_rounds": jrec["carbon_rounds"],
            "neon_rounds": jrec["neon_rounds"],
            "review_rows": jrec["review_rows"],
            "feishu_sent": jrec["feishu_sent"],
            "job_id": jrec["job_id"],
            "result_file": jrec["result_file"],
            "error_summary": jrec["error_summary"],
            "source_path": jrec["source_path"],
        }, ts)

    # Preserve any legacy vqa_registry.db passed record that has neither qc_uploads file nor job dir
    for sha, vrec in reg_by_sha.items():
        vfn = vrec.get("input_filename") or ""
        if sha in matched_val_shas or (vfn and vfn in matched_val_names):
            continue
        if vrec.get("state") not in ("result_pass", "ready"):
            continue
        key = f"val_job::{vrec['job_id']}"
        seen_validation.add(key)
        upsert_validation(conn, {
            "item_key": key,
            "package_name": vfn,
            "category": vrec.get("category") or "",
            "video_id": vrec.get("video_id") or "",
            "batch_group": "validation_jobs",
            "size_mb": 0.0,
            "file_sha256": sha,
            "auto_status": map_val_state(vrec["state"]),
            "validation_outcome": vrec.get("outcome") or "",
            "argon_rounds": int(vrec.get("argon_rounds") or 0),
            "carbon_rounds": int(vrec.get("carbon_rounds") or 0),
            "neon_rounds": int(vrec.get("neon_rounds") or 0),
            "review_rows": vrec.get("review_rows"),
            "feishu_sent": int(vrec.get("feishu_sent") or 0),
            "job_id": vrec["job_id"],
            "result_file": vrec.get("friendly_filename") or vrec.get("result_path") or "",
            "error_summary": vrec.get("error_summary") or "",
            "source_path": str(VALIDATION_JOBS_DIR / vrec["job_id"]),
        }, ts)

    # Clean up invalid leftover validation rows (e.g. excluded aggregate zips or removed files with no job)
    for row in conn.execute("SELECT item_key FROM validation_items").fetchall():
        if row["item_key"] not in seen_validation:
            conn.execute("DELETE FROM validation_items WHERE item_key = ?", (row["item_key"],))

    conn.commit()
    export_all_csvs(conn)
    return {
        "synced_at": ts,
        "authoring_count": conn.execute("SELECT COUNT(*) FROM authoring_items").fetchone()[0],
        "validation_count": conn.execute("SELECT COUNT(*) FROM validation_items").fetchone()[0],
    }


def atomic_write_csv(path: Path, headers: list[str], rows: list[list]):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    with tmp.open("w", encoding="utf-8-sig", newline="") as f:
        w = csv.writer(f)
        w.writerow(headers)
        w.writerows(rows)
    tmp.replace(path)
    try:
        os.chmod(path, 0o664)
    except Exception:
        pass


def export_all_csvs(conn: sqlite3.Connection):
    a_rows_db = conn.execute(
        "SELECT * FROM authoring_items ORDER BY category, batch_name, video_name"
    ).fetchall()
    a_headers = [
        "条目ID", "分类", "批次压缩包", "视频文件名", "视频ID", "大小MB",
        "当前状态", "自动状态", "人工覆盖状态", "负责人", "备注",
        "出题任务目录", "来源路径", "更新时间",
    ]
    a_rows = []
    for r in a_rows_db:
        eff = r["manual_status"] or r["auto_status"]
        a_rows.append([
            r["item_key"], r["category"], r["batch_name"], r["video_name"], r["video_id"],
            r["size_mb"], eff, r["auto_status"], r["manual_status"],
            r["owner"], r["note"], r["job_path"], r["source_path"], r["updated_at"],
        ])
    atomic_write_csv(AUTHORING_CSV, a_headers, a_rows)
    if AUTHORING_PROJECT_DIR.is_dir():
        if AUTHORING_PROJECT_CSV_LINK.is_symlink() or AUTHORING_PROJECT_CSV_LINK.exists():
            if not AUTHORING_PROJECT_CSV_LINK.is_symlink():
                AUTHORING_PROJECT_CSV_LINK.unlink()
        if not AUTHORING_PROJECT_CSV_LINK.exists():
            AUTHORING_PROJECT_CSV_LINK.symlink_to("../authoring_registry.csv")

    v_rows_db = conn.execute(
        "SELECT * FROM validation_items ORDER BY batch_group, package_name"
    ).fetchall()
    v_headers = [
        "条目ID", "题包文件名", "分类", "视频ID", "所属批次", "大小MB",
        "当前状态", "自动判定", "Argon轮次", "Carbon轮次", "Neon轮次",
        "待复核条数", "已发飞书", "任务ID", "结果文件", "异常说明",
        "负责人", "备注", "文件SHA256", "来源路径", "更新时间",
    ]
    v_rows = []
    for r in v_rows_db:
        eff = r["manual_status"] or r["auto_status"]
        v_rows.append([
            r["item_key"], r["package_name"], r["category"], r["video_id"], r["batch_group"],
            r["size_mb"], eff, r["validation_outcome"],
            r["argon_rounds"], r["carbon_rounds"], r["neon_rounds"],
            "" if r["review_rows"] is None else r["review_rows"],
            r["feishu_sent"], r["job_id"], r["result_file"], r["error_summary"],
            r["owner"], r["note"], r["file_sha256"], r["source_path"], r["updated_at"],
        ])
    atomic_write_csv(VALIDATION_CSV, v_headers, v_rows)

    m_headers = [
        "流水线", "所属项目分表", "批次/来源", "分类", "视频ID", "视频/题包名称",
        "当前状态", "进度详情", "大小MB", "负责人", "备注/异常",
        "来源路径", "文件SHA256", "条目ID", "更新时间",
    ]
    m_rows = []
    for r in a_rows_db:
        eff = r["manual_status"] or r["auto_status"]
        detail = r["job_path"] or "尚未初始化出题任务"
        m_rows.append([
            "出题(authoring)", "authoring/authoring_registry.csv", r["batch_name"],
            r["category"], r["video_id"], r["video_name"], eff, detail,
            r["size_mb"], r["owner"], r["note"], r["source_path"], "",
            r["item_key"], r["updated_at"],
        ])
    for r in v_rows_db:
        eff = r["manual_status"] or r["auto_status"]
        if r["job_id"]:
            detail = f"A:{r['argon_rounds']} C:{r['carbon_rounds']} N:{r['neon_rounds']} | 待复核:{r['review_rows'] if r['review_rows'] is not None else '-'} | job:{r['job_id']}"
        else:
            detail = "尚未入队测试"
        note_or_err = " | ".join(x for x in [r["note"], r["error_summary"]] if x)
        m_rows.append([
            "Gemini测试(validation)", "VideoQA_Validation_Workflow/validation_registry.csv", r["batch_group"],
            r["category"], r["video_id"], r["package_name"], eff, detail,
            r["size_mb"], r["owner"], note_or_err, r["source_path"], r["file_sha256"],
            r["item_key"], r["updated_at"],
        ])
    atomic_write_csv(MASTER_CSV, m_headers, m_rows)


def cmd_summary(conn: sqlite3.Connection):
    print("=== 出题分表汇总 (authoring_items) ===")
    for r in conn.execute(
        "SELECT COALESCE(NULLIF(manual_status,''), auto_status) AS st, COUNT(*) AS cnt FROM authoring_items GROUP BY st ORDER BY cnt DESC"
    ).fetchall():
        print(f"  {r['st']}: {r['cnt']}")
    print("=== Gemini测试分表汇总 (validation_items) ===")
    for r in conn.execute(
        "SELECT COALESCE(NULLIF(manual_status,''), auto_status) AS st, COUNT(*) AS cnt FROM validation_items GROUP BY st ORDER BY cnt DESC"
    ).fetchall():
        print(f"  {r['st']}: {r['cnt']}")


def cmd_update(conn: sqlite3.Connection, item_key: str, status: str | None, owner: str | None, note: str | None, video_id: str | None):
    ts = now_cn()
    table = "authoring_items" if item_key.startswith("authoring") else "validation_items"
    row = conn.execute(f"SELECT item_key FROM {table} WHERE item_key = ?", (item_key,)).fetchone()
    if not row:
        raise SystemExit(f"item_key not found in {table}: {item_key}")
    sets, vals = ["updated_at = ?"], [ts]
    if status is not None:
        sets.append("manual_status = ?")
        vals.append(status)
    if owner is not None:
        sets.append("owner = ?")
        vals.append(owner)
    if note is not None:
        sets.append("note = ?")
        vals.append(note)
    if video_id is not None:
        sets.append("video_id = ?")
        vals.append(video_id)
    vals.append(item_key)
    conn.execute(f"UPDATE {table} SET {', '.join(sets)} WHERE item_key = ?", vals)
    conn.commit()
    export_all_csvs(conn)
    print(f"Updated {item_key} and refreshed all CSVs.")


def main():
    p = argparse.ArgumentParser(description="Server-local VQA master & sub-table registry")
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("sync", help="Scan disk + jobs + vqa_registry.db and refresh master & sub-table CSVs")
    sub.add_parser("summary", help="Print status counts")
    u = sub.add_parser("update", help="Set manual status/owner/note for an item_key")
    u.add_argument("item_key")
    u.add_argument("--status", default=None)
    u.add_argument("--owner", default=None)
    u.add_argument("--note", default=None)
    u.add_argument("--video-id", default=None)
    args = p.parse_args()

    conn = connect()
    try:
        if args.cmd == "sync":
            res = sync_all(conn)
            print(json.dumps(res, ensure_ascii=False))
            cmd_summary(conn)
        elif args.cmd == "summary":
            cmd_summary(conn)
        elif args.cmd == "update":
            cmd_update(conn, args.item_key, args.status, args.owner, args.note, args.video_id)
    finally:
        conn.close()


if __name__ == "__main__":
    main()
