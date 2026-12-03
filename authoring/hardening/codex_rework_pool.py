#!/usr/bin/env python3
"""
Parallel Codex CLI Dynamic Rework & Method-1 Hardening Pool.

Orchestrates concurrent `codex exec` workers for:
1) Priority 1: Difficulty-failed ("too-easy") packs -> Method-1 targeted hardening (`harden`)
2) Priority 2: Visual QC-rejected packs -> Surgical visual rework + difficulty preservation (`pi_fix`)

Production safeguards:
- Host-wide concurrency cap (`MAX_GLOBAL_CODEX` with `GUARD_RESERVE` slot reserved for failover guard)
- Multi-account load balancing & cooldown rotation (`CODEX_ACCOUNTS` env var)
- Log-inactivity stall watchdog (auto-kills stalled/reconnecting sessions and rotates accounts)
- Disk free-space & MemAvailable guards
- Fast deterministic `/tmp` verification via `validation/receive.py` (zero persistent disk bloat)
- Atomic `fcntl.flock` registration into `supply_pool.json` + evaluation queue (NEVER reuses old scores!)
"""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import signal
import subprocess
import sys
import threading
import time

VQA_ROOT = Path(os.environ.get("VQA_ROOT", str(Path(__file__).resolve().parents[2])))
VAL_ROOT = Path(os.environ.get("VAL_WORKFLOW_ROOT", str(VQA_ROOT / "VideoQA_Validation_Workflow")))
VENV_PY = os.environ.get("VQA_PYTHON", sys.executable)
RECEIVE_PY = str(VAL_ROOT / "validation" / "receive.py")
CODEX_BIN = os.environ.get("CODEX_BIN", "codex")

POOL_PATH = Path(os.environ.get("SUPPLY_POOL_PATH", str(VQA_ROOT / "registry" / "supply_pool.json")))
POOL_LOCK = Path(os.environ.get("SUPPLY_POOL_LOCK", str(VQA_ROOT / "registry" / "supply_pool.lock")))
DELEG_PATH = Path(os.environ.get("DELEGATED_MANIFEST_PATH", str(VQA_ROOT / "registry" / "delegated_tasks.json")))
QUEUE_PATH = Path(os.environ.get("EVAL_QUEUE_PATH", str(VQA_ROOT / "eval_queue.json")))
RESULTS_DIR = Path(os.environ.get("VAL_RESULTS_DIR", str(VAL_ROOT / "results")))

HARDEN_MANIFEST = Path(os.environ.get("HARDEN_MANIFEST_PATH", str(VQA_ROOT / "authoring" / "harden_inbox" / "harden_manifest.json")))
HARDEN_OUT = Path(os.environ.get("HARDEN_OUT_DIR", str(VQA_ROOT / "authoring" / "harden_inbox" / "hardened")))
REWORK_DIR = Path(os.environ.get("REWORK_INBOX_DIR", str(VQA_ROOT / "authoring" / "rework_inbox")))
REWORK_OUT = Path(os.environ.get("REWORK_OUT_DIR", str(VQA_ROOT / "authoring" / "rework_inbox" / "fixed")))
HARDEN_BRIEF = os.environ.get(
    "HARDEN_BRIEF_PATH",
    str(Path(__file__).resolve().parent / "templates" / "method1_hardening_brief.md"),
)

LOG_DIR = Path(os.environ.get("REWORK_LOG_DIR", str(VQA_ROOT / "logs" / "rework_pool_runs")))
SUMMARY_PATH = Path(os.environ.get("REWORK_SUMMARY_PATH", str(VQA_ROOT / "logs" / "rework_pool_summary.json")))
POOL_LOG = Path(os.environ.get("REWORK_POOL_LOG", str(VQA_ROOT / "logs" / "rework_pool.log")))

MAX_GLOBAL_CODEX = int(os.environ.get("MAX_GLOBAL_CODEX", "6"))
GUARD_RESERVE = int(os.environ.get("GUARD_RESERVE", "1"))
MAX_POOL_THREADS = int(os.environ.get("MAX_POOL_THREADS", "5"))
STALL_TIMEOUT = int(os.environ.get("STALL_TIMEOUT", "420"))
RECONNECT_STALL_TIMEOUT = int(os.environ.get("RECONNECT_STALL_TIMEOUT", "180"))
MAX_RUN_SECONDS = int(os.environ.get("MAX_RUN_SECONDS", str(25 * 60)))
MIN_FREE_GB = float(os.environ.get("MIN_FREE_GB", "15.0"))
MIN_MEM_MB = int(os.environ.get("MIN_MEM_MB", "3500"))
MAX_PER_ACCOUNT = int(os.environ.get("MAX_PER_ACCOUNT", "4"))

ALLOWED_CATS = tuple(
    c.strip() for c in os.environ.get("ALLOWED_CATS", "影视,文化与政治,音乐").split(",") if c.strip()
)
CAT_PRIORITY = {cat: idx for idx, cat in enumerate(ALLOWED_CATS)}
ACCOUNTS = [
    a.strip()
    for a in os.environ.get("CODEX_ACCOUNTS", os.environ.get("CODEX_HOME", os.path.expanduser("~/.codex"))).split(",")
    if a.strip()
]

state_lock = threading.Lock()
acct_active: dict[str, int] = {}
acct_cooldown: dict[str, float] = {}
acct_rr_idx = 0
in_flight_tags: set[str] = set()


def log(msg: str) -> None:
    ts = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    line = f"[{ts}] {msg}"
    print(line, flush=True)
    try:
        POOL_LOG.parent.mkdir(parents=True, exist_ok=True)
        with POOL_LOG.open("a", encoding="utf-8") as f:
            f.write(line + "\n")
    except Exception:
        pass


def count_live_codex_exec() -> tuple[int, bool]:
    """Count live `codex exec` worker processes via /proc (Linux)."""
    cnt = 0
    guard_alive = False
    if not os.path.isdir("/proc"):
        return len(in_flight_tags), False
    for pid in os.listdir("/proc"):
        if not pid.isdigit():
            continue
        try:
            parts = [x.decode("utf-8", "ignore") for x in open(f"/proc/{pid}/cmdline", "rb").read().split(b"\x00") if x]
            if len(parts) >= 2 and os.path.basename(parts[0]) == "codex" and parts[1] == "exec":
                cnt += 1
                if any("codex_failover_runbook" in a for a in parts):
                    guard_alive = True
        except Exception:
            pass
    return cnt, guard_alive


def get_free_gb(path: Path) -> float:
    return shutil.disk_usage(path).free / (1024**3)


def get_mem_avail_mb() -> int:
    try:
        with open("/proc/meminfo", encoding="utf-8") as f:
            for line in f:
                if line.startswith("MemAvailable:"):
                    return int(line.split()[1]) // 1024
    except Exception:
        pass
    return 99999


def sha256_file(path: str | Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for ch in iter(lambda: f.read(1048576), b""):
            h.update(ch)
    return h.hexdigest()


def load_summary() -> dict:
    if SUMMARY_PATH.is_file():
        try:
            return json.loads(SUMMARY_PATH.read_text(encoding="utf-8"))
        except Exception:
            pass
    return {"updated_at": "", "tasks": {}}


def save_summary(summary: dict) -> None:
    SUMMARY_PATH.parent.mkdir(parents=True, exist_ok=True)
    summary["updated_at"] = datetime.now(timezone.utc).isoformat()
    tmp = SUMMARY_PATH.with_suffix(".tmp")
    tmp.write_text(json.dumps(summary, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, SUMMARY_PATH)


def pick_account() -> str:
    global acct_rr_idx
    with state_lock:
        now = time.time()
        avail = [a for a in ACCOUNTS if os.path.isdir(a) and acct_cooldown.get(a, 0) <= now and acct_active.get(a, 0) < MAX_PER_ACCOUNT]
        if not avail:
            avail = [a for a in ACCOUNTS if os.path.isdir(a) and acct_active.get(a, 0) < MAX_PER_ACCOUNT]
        if not avail:
            avail = [a for a in ACCOUNTS if os.path.isdir(a)] or ACCOUNTS
        avail.sort(key=lambda a: (acct_active.get(a, 0), (ACCOUNTS.index(a) - acct_rr_idx) % max(1, len(ACCOUNTS))))
        chosen = avail[0]
        acct_rr_idx += 1
        acct_active[chosen] = acct_active.get(chosen, 0) + 1
        return chosen


def release_account(acct: str) -> None:
    with state_lock:
        acct_active[acct] = max(0, acct_active.get(acct, 0) - 1)


def cool_account(acct: str, secs: int = 300) -> None:
    with state_lock:
        acct_cooldown[acct] = time.time() + secs


def discover_ready_tasks() -> list[dict]:
    """Discover prioritized Method-1 hardening tasks and visual-QC rework tasks."""
    tasks: list[dict] = []

    # 1a. Explicit Method-1 hardening manifest
    if HARDEN_MANIFEST.is_file():
        try:
            hm = json.loads(HARDEN_MANIFEST.read_text(encoding="utf-8"))
            for idx, it in enumerate(hm.get("items", [])):
                src_zip = str(it.get("source_zip", ""))
                if not src_zip or not os.path.isfile(src_zip):
                    continue
                tag = it["tag"]
                cat = it.get("category", ALLOWED_CATS[0] if ALLOWED_CATS else "General")
                tasks.append(
                    {
                        "tag": tag,
                        "kind": "harden",
                        "priority": (0, idx),
                        "category": cat,
                        "task_id": it.get("task_id", tag),
                        "video_id": it.get("video_id", tag),
                        "source_zip": src_zip,
                        "results_zip": str(it.get("results_zip", "")),
                        "qc_report": "",
                        "out_zip": str(it.get("out_zip") or (HARDEN_OUT / f"reviewer_{cat}_{tag}.zip")),
                        "brief": str(it.get("brief") or HARDEN_BRIEF),
                        "section": it.get("section", tag),
                    }
                )
        except Exception as e:
            log(f"DISCOVER_ERR harden_manifest: {e}")

    # 1b. Dynamic discovery of `result_fail_too_easy` items in supply_pool.json
    if POOL_PATH.is_file():
        try:
            p_all = json.loads(POOL_PATH.read_text(encoding="utf-8"))
            for idx_e, it in enumerate(p_all.get("items", [])):
                if it.get("status") != "result_fail_too_easy":
                    continue
                src_z = str(it.get("path", ""))
                if not src_z or not os.path.isfile(src_z):
                    continue
                orig_tag = str(it.get("tag", ""))
                sha8 = str(it.get("sha256", ""))[:8]
                cat = str(it.get("category") or "")
                if ALLOWED_CATS and cat not in ALLOWED_CATS:
                    continue
                rz_matches = sorted(RESULTS_DIR.glob(f"*{sha8}*results.zip")) if (sha8 and RESULTS_DIR.is_dir()) else []
                rz = str(rz_matches[-1]) if rz_matches else ""
                tag = f"{orig_tag}_harden_v2"
                tasks.append(
                    {
                        "tag": tag,
                        "kind": "harden_pool_easy",
                        "priority": (0, 100 + idx_e),
                        "category": cat,
                        "task_id": orig_tag,
                        "video_id": orig_tag,
                        "source_zip": src_z,
                        "results_zip": rz,
                        "qc_report": "",
                        "out_zip": str(HARDEN_OUT / f"reviewer_{cat}_{tag}.zip"),
                        "brief": HARDEN_BRIEF,
                        "section": f"Too-Easy Pack {orig_tag} -> {tag}",
                    }
                )
        except Exception as e:
            log(f"DISCOVER_ERR pool_easy: {e}")

    # 2. Priority 2: Visual QC rework inbox (`manifest.json`, ignores `.part` in-progress transfers)
    mp = REWORK_DIR / "manifest.json"
    if mp.is_file():
        try:
            m = json.loads(mp.read_text(encoding="utf-8"))
            deleg_tids: set[int] = set()
            if DELEG_PATH.is_file():
                try:
                    deleg_tids = {int(x) for x in json.loads(DELEG_PATH.read_text(encoding="utf-8")).get("task_ids", [])}
                except Exception:
                    pass
            for it in m.get("items", []):
                if int(it.get("task_id", -1)) in deleg_tids:
                    continue
                cat = it.get("category", "")
                if ALLOWED_CATS and cat not in ALLOWED_CATS:
                    continue
                sz = it.get("source_zip", "")
                if not sz:
                    continue
                src_p = REWORK_DIR / sz
                part_p = REWORK_DIR / (sz + ".part")
                if not src_p.is_file() or part_p.exists():
                    continue
                tid = it.get("task_id", 0)
                vid = it.get("video_id", f"t{tid}")
                safe_vid = re.sub(r"[^A-Za-z0-9_-]+", "_", str(vid))[:40]
                tag = f"rework_t{tid}_{safe_vid}_v2"
                qcs = [str(REWORK_DIR / q) for q in it.get("qc_reports", [])]
                qc_md = next((q for q in qcs if q.endswith("qc-report.md")), qcs[0] if qcs else "")
                rz = str(REWORK_DIR / it["results_zip"]) if it.get("results_zip") else ""
                tasks.append(
                    {
                        "tag": tag,
                        "kind": "pi_fix",
                        "priority": (1, CAT_PRIORITY.get(cat, 9), tid),
                        "category": cat,
                        "task_id": tid,
                        "video_id": vid,
                        "source_zip": str(src_p),
                        "results_zip": rz,
                        "qc_report": qc_md,
                        "qc_reports_all": qcs,
                        "rejected_items": it.get("rejected_items", []),
                        "out_zip": str(REWORK_OUT / f"reviewer_{cat}_{tag}.zip"),
                    }
                )
        except Exception as e:
            log(f"DISCOVER_ERR rework_inbox: {e}")

    tasks.sort(key=lambda x: x["priority"])
    return tasks


def verify_via_receive(zip_path: str | Path) -> tuple[bool, str]:
    """Fast deterministic receiver + binding validation in /tmp (zero persistent workspace bloat)."""
    tmp_out = Path(f"/tmp/vqa_recv_chk_{os.getpid()}_{threading.get_ident()}_{int(time.time())}")
    try:
        p = subprocess.run(
            [VENV_PY, "-X", "utf8", RECEIVE_PY, str(zip_path), "--output", str(tmp_out)],
            cwd=str(VAL_ROOT),
            text=True,
            capture_output=True,
            timeout=180,
        )
        return p.returncode == 0, (p.stdout + p.stderr)[-500:]
    finally:
        shutil.rmtree(tmp_out, ignore_errors=True)


def register_verified_pack(task: dict) -> str:
    zpath = task["out_zip"]
    sha = sha256_file(zpath)
    tag = task["tag"]
    POOL_LOCK.parent.mkdir(parents=True, exist_ok=True)
    with open(POOL_LOCK, "w") as lf:
        fcntl.flock(lf, fcntl.LOCK_EX)
        pool = json.loads(POOL_PATH.read_text(encoding="utf-8")) if POOL_PATH.is_file() else {"items": []}
        existing_tags = {it.get("tag") for it in pool.get("items", [])}
        if tag not in existing_tags:
            loc_cnt = sum(1 for x in pool.get("items", []) if x.get("lane") == "local_eval" and x.get("status") == "assigned_local")
            rem_cnt = sum(1 for x in pool.get("items", []) if x.get("lane") == "remote_pool" and x.get("status") == "ready")
            use_remote = rem_cnt <= loc_cnt
            pool["items"].append(
                {
                    "tag": tag,
                    "lane": "remote_pool" if use_remote else "local_eval",
                    "status": "ready" if use_remote else "assigned_local",
                    "category": task["category"],
                    "path": zpath,
                    "sha256": sha,
                    "reworked_from_task": task.get("task_id"),
                    "rework_kind": task["kind"],
                    "added_at": datetime.now(timezone.utc).isoformat(),
                }
            )
        tmp = POOL_PATH.with_suffix(".tmp")
        tmp.write_text(json.dumps(pool, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        os.replace(tmp, POOL_PATH)

    with state_lock:
        if QUEUE_PATH.is_file():
            q = json.loads(QUEUE_PATH.read_text(encoding="utf-8"))
            items = q.get("items", q) if isinstance(q, dict) else q
            if isinstance(items, list) and not any(isinstance(x, dict) and x.get("tag") == tag for x in items):
                items.append(
                    {
                        "tag": tag,
                        "category": task["category"],
                        "path": zpath,
                        "zip_path": zpath,
                        "sha256": sha,
                        "priority": "P0",
                    }
                )
                tmpq = QUEUE_PATH.with_suffix(".tmp")
                tmpq.write_text(json.dumps(q, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
                os.replace(tmpq, QUEUE_PATH)
    return sha


def build_prompt(task: dict) -> str:
    if task["kind"] in ("harden", "harden_pool_easy"):
        return (
            f"Read {task['brief']} and execute ONLY THIS ONE PACK: {task['section']}. "
            f"Source ZIP: {task['source_zip']}. Original Results ZIP: {task['results_zip']}. "
            f"Target output ZIP: {task['out_zip']}. "
            f"Rules: (1) NEVER use rm -rf (use Python shutil.rmtree). "
            f"(2) Extract & genuinely visually inspect real frames silently (<=3 images per turn, resize wide frames to <=1280px). "
            f"(3) Keep already-hard questions intact; upgrade 3-4 easiest questions (where frontier models aced both rounds) into genuine silent-visual Plan-C+ hard questions with unambiguous frame-verified ground truth. "
            f"(4) Edit BOTH Chinese & English in questions.bilingual.json, regenerate exact English questions.json, update audit.production.json rubrics & ALL content/language/rubric hash bindings expected by VideoQA_Validation_Workflow/validation/receive.py, rebuild review.html & review_manifest.json, and write ONLY {task['out_zip']} (preserving video.mp4 unchanged, NEVER modifying source files). "
            f"(5) Clean up any temp work dir in /tmp after building the ZIP. "
            f"(6) Test {task['out_zip']} with `{VENV_PY} -X utf8 {RECEIVE_PY} {task['out_zip']} --output /tmp/chk_{task['tag']}` (confirm rc=0, then delete /tmp/chk_{task['tag']} with shutil.rmtree). "
            f"(7) Do NOT edit supply_pool.json or eval_queue.json (the pool controller registers it automatically). Exit immediately once verified!"
        )
    return (
        f"Fix ONLY THIS ONE QC-rejected VideoQA pack end-to-end: tag={task['tag']} (category={task['category']}, task_id={task['task_id']}, video_id={task['video_id']}). "
        f"Source ZIP: {task['source_zip']}. "
        f"QC Report: {task['qc_report']}. "
        f"Original Evaluation Results ZIP (inspect R1/R2 scores & misses so your fix preserves difficulty and does NOT make the pack too easy): {task['results_zip']}. "
        f"Target output ZIP: {task['out_zip']}. "
        f"Rules: "
        f"(1) NEVER use rm -rf (use Python shutil.rmtree). "
        f"(2) Read the QC Report completely to understand EVERY rejected item, timestamp, factual error, cutoff leak, or ambiguity. "
        f"(3) Extract & genuinely visually inspect actual video frames silently around every defective timestamp (<=3 images per turn, resize wide frames to <=1280px). "
        f"(4) Apply clean, surgical fixes to EVERY rejected question (and if original difficulty margin was tight, harden 1-2 easiest questions using verified silent visual evidence). "
        f"(5) Edit BOTH Chinese & English in questions.bilingual.json, regenerate exact English questions.json, update audit.production.json rubrics & ALL language/rubric hash bindings expected by validation/receive.py, rebuild review.html & review_manifest.json, normalize the ZIP top-level directory to `review/` while preserving video.mp4 bytes unchanged, and write ONLY {task['out_zip']}. Clean up temp dirs afterwards. "
        f"(6) Verify {task['out_zip']} with `{VENV_PY} -X utf8 {RECEIVE_PY} {task['out_zip']} --output /tmp/chk_{task['tag']}` (confirm rc=0, then remove /tmp/chk_{task['tag']}). "
        f"(7) Do NOT edit supply_pool.json or eval_queue.json. Exit immediately once verified!"
    )


def worker_thread(task: dict) -> None:
    tag = task["tag"]
    run_log = LOG_DIR / f"{tag}.log"
    prompt = build_prompt(task)
    final_res = {"status": "failed", "kind": task["kind"], "category": task["category"], "task_id": task.get("task_id"), "out_zip": task["out_zip"]}

    try:
        for attempt in range(1, 4):
            codex_home = pick_account()
            env = os.environ.copy()
            env["CODEX_HOME"] = codex_home

            cmd = [
                CODEX_BIN, "exec",
                "--dangerously-bypass-approvals-and-sandbox",
                "--skip-git-repo-check",
                "--color", "never",
                "-c", 'model_reasoning_effort="medium"',
                "-C", str(VQA_ROOT),
                prompt,
            ]
            log(f"[{tag}] START attempt={attempt} acct={os.path.basename(codex_home)} cat={task['category']} kind={task['kind']}")
            with run_log.open("a", encoding="utf-8") as lf:
                lf.write(f"\n=== ATTEMPT {attempt} CODEX_HOME={codex_home} ({datetime.now(timezone.utc).isoformat()}) ===\n")
                lf.flush()
                proc = subprocess.Popen(cmd, env=env, stdout=lf, stderr=subprocess.STDOUT, start_new_session=True)
                t0 = time.time()
                last_sz = run_log.stat().st_size
                last_growth = t0
                why = "exited"
                while proc.poll() is None:
                    time.sleep(15)
                    now = time.time()
                    cur_sz = run_log.stat().st_size
                    if cur_sz > last_sz:
                        last_sz = cur_sz
                        last_growth = now
                    idle_s = now - last_growth
                    tail_chk = run_log.read_text(errors="ignore")[-300:] if idle_s >= RECONNECT_STALL_TIMEOUT else ""
                    if (idle_s >= RECONNECT_STALL_TIMEOUT and "Reconnecting..." in tail_chk) or (idle_s >= STALL_TIMEOUT):
                        why = "stalled"
                        log(f"[{tag}] WATCHDOG killing stalled codex (idle {int(idle_s)}s)")
                        cool_account(codex_home, 300)
                        try:
                            os.killpg(os.getpgid(proc.pid), signal.SIGTERM)
                            time.sleep(3)
                            if proc.poll() is None:
                                os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
                        except Exception:
                            pass
                        break
                    if (now - t0) >= MAX_RUN_SECONDS:
                        why = "max_timeout"
                        log(f"[{tag}] WATCHDOG max timeout")
                        try:
                            os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
                        except Exception:
                            pass
                        break
                rc = proc.poll()
            release_account(codex_home)

            tail = run_log.read_text(errors="ignore")[-2500:].lower()
            if "usage limit" in tail or "at capacity" in tail:
                cool_account(codex_home, 600)

            if os.path.isfile(task["out_zip"]) and os.path.getsize(task["out_zip"]) > 100_000:
                ok, msg = verify_via_receive(task["out_zip"])
                log(f"[{tag}] independent receive.py ok={ok} (rc={rc} why={why})")
                if ok:
                    sha = register_verified_pack(task)
                    final_res = {
                        "status": "verified_and_registered",
                        "kind": task["kind"],
                        "category": task["category"],
                        "task_id": task.get("task_id"),
                        "sha256": sha,
                        "out_zip": task["out_zip"],
                        "finished_at": datetime.now(timezone.utc).isoformat(),
                    }
                    break
                log(f"[{tag}] receive.py failed: {msg[:300]}")
            else:
                log(f"[{tag}] attempt {attempt} ended without valid out_zip (rc={rc} why={why})")
    except Exception as e:
        log(f"[{tag}] WORKER EXCEPTION: {e}")
        final_res["error"] = str(e)
    finally:
        with state_lock:
            in_flight_tags.discard(tag)
            summary = load_summary()
            summary.setdefault("tasks", {})[tag] = final_res
            save_summary(summary)
        log(f"[{tag}] FINAL -> {final_res['status']}")


def main() -> None:
    parser = argparse.ArgumentParser(description="Parallel Codex CLI Dynamic Rework & Hardening Pool")
    parser.add_argument("--once", action="store_true", help="Discover and print pending tasks once, then exit")
    args = parser.parse_args()

    LOG_DIR.mkdir(parents=True, exist_ok=True)
    HARDEN_OUT.mkdir(parents=True, exist_ok=True)
    REWORK_OUT.mkdir(parents=True, exist_ok=True)

    if args.once:
        tasks = discover_ready_tasks()
        print(json.dumps({"discovered": len(tasks), "tags": [t["tag"] for t in tasks]}, ensure_ascii=False, indent=2))
        return

    log(f"REWORK_POOL_STARTED (max_global={MAX_GLOBAL_CODEX}, reserve={GUARD_RESERVE}, threads={MAX_POOL_THREADS}, min_free_gb={MIN_FREE_GB})")
    while True:
        try:
            free_gb = get_free_gb(VQA_ROOT)
            if free_gb < MIN_FREE_GB:
                log(f"DISK_PAUSE: free={free_gb:.1f} GiB < {MIN_FREE_GB} GiB, waiting 60s...")
                time.sleep(60)
                continue
            mem_mb = get_mem_avail_mb()
            if mem_mb < MIN_MEM_MB:
                log(f"MEM_PAUSE: MemAvailable={mem_mb} MiB < {MIN_MEM_MB}, waiting 30s...")
                time.sleep(30)
                continue

            tasks = discover_ready_tasks()
            with state_lock:
                summary = load_summary()
                done_map = summary.get("tasks", {})
                pool_tags: set[str] = set()
                if POOL_PATH.is_file():
                    try:
                        with open(POOL_LOCK, "w") as lf:
                            fcntl.flock(lf, fcntl.LOCK_SH)
                            p = json.loads(POOL_PATH.read_text(encoding="utf-8"))
                            pool_tags = {it.get("tag") for it in p.get("items", [])}
                    except Exception:
                        pass

                pending = [
                    t
                    for t in tasks
                    if t["tag"] not in in_flight_tags
                    and t["tag"] not in pool_tags
                    and done_map.get(t["tag"], {}).get("status") not in ("verified_and_registered", "failed")
                ]
                cur_pool_active = len(in_flight_tags)

            live_total, guard_alive = count_live_codex_exec()
            effective_cap = MAX_GLOBAL_CODEX if guard_alive else (MAX_GLOBAL_CODEX - GUARD_RESERVE)
            slots = min(MAX_POOL_THREADS - cur_pool_active, max(0, effective_cap - live_total))

            if pending and slots > 0:
                for t in pending[:slots]:
                    with state_lock:
                        in_flight_tags.add(t["tag"])
                    th = threading.Thread(target=worker_thread, args=(t,), daemon=True)
                    th.start()
                    time.sleep(1)

            time.sleep(15)
        except Exception as e:
            log(f"LOOP_ERR: {e}")
            time.sleep(30)


if __name__ == "__main__":
    main()
