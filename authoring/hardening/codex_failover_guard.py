#!/usr/bin/env python3
"""
Autonomous Codex CLI Production Failover Guard.

Activates when `force_codex_takeover.flag` exists OR orchestrator heartbeat is stale (>= STALE_SECONDS).
Responsibilities:
1) Keeps up to MAX_RELAYS disjoint local evaluation relays fed (resumes unlocked `partial` jobs first).
2) Safe disk sweep when disk usage >= DISK_SWEEP_PCT (cleans already-delivered staging/job/uploaded artifacts).
3) Deterministic pre-staging via `scripts/pi_batch_prepare.py` (auto-repairs 0-byte staging JPGs).
4) 1-pack-per-invocation bounded `codex exec` with stall watchdog & multi-account fallback.
"""
from __future__ import annotations

from datetime import datetime, timezone
import fcntl
import json
import os
from pathlib import Path
import re
import shutil
import signal
import subprocess
import sys
import time

VQA_ROOT = Path(os.environ.get("VQA_ROOT", str(Path(__file__).resolve().parents[2])))
VAL_ROOT = Path(os.environ.get("VAL_WORKFLOW_ROOT", str(VQA_ROOT / "VideoQA_Validation_Workflow")))
VENV_PY = os.environ.get("VQA_PYTHON", sys.executable)
CODEX_BIN = os.environ.get("CODEX_BIN", "codex")

HB_PATH = Path(os.environ.get("HEARTBEAT_PATH", str(VQA_ROOT / "registry" / "orchestrator_heartbeat.json")))
FORCE_FLAG = Path(os.environ.get("FORCE_TAKEOVER_FLAG", str(VQA_ROOT / "registry" / "force_codex_takeover.flag")))
POOL_PATH = Path(os.environ.get("SUPPLY_POOL_PATH", str(VQA_ROOT / "registry" / "supply_pool.json")))
POOL_LOCK = Path(os.environ.get("SUPPLY_POOL_LOCK", str(VQA_ROOT / "registry" / "supply_pool.lock")))
LOG_PATH = Path(os.environ.get("FAILOVER_LOG_PATH", str(VQA_ROOT / "logs" / "codex_failover_guard.log")))
CODEX_LOG_DIR = Path(os.environ.get("FAILOVER_RUN_LOG_DIR", str(VQA_ROOT / "logs" / "codex_failover_runs")))
SUMMARY_PATH = Path(os.environ.get("FAILOVER_SUMMARY_PATH", str(VQA_ROOT / "logs" / "codex_worker_summary.json")))
RUNBOOK_PATH = Path(
    os.environ.get(
        "FAILOVER_RUNBOOK_PATH",
        str(Path(__file__).resolve().parent / "templates" / "codex_failover_runbook.md"),
    )
)

RES_DIR = Path(os.environ.get("VAL_RESULTS_DIR", str(VAL_ROOT / "results")))
JOBS_DIR = Path(os.environ.get("VAL_JOBS_DIR", str(VAL_ROOT / "jobs")))
STAGING_DIR = Path(os.environ.get("PI_STAGING_DIR", str(VQA_ROOT / "pi_staging")))
DELIV_DIR = Path(os.environ.get("DELIVERIES_DIR", str(VQA_ROOT / "deliveries")))
RCLONE_REMOTE = os.environ.get("RCLONE_DELIVERY_REMOTE", "")

STALE_SECONDS = int(os.environ.get("FAILOVER_STALE_SECONDS", str(75 * 60)))
STALL_TIMEOUT = int(os.environ.get("STALL_TIMEOUT", "420"))
MAX_RUN_SECONDS = int(os.environ.get("MAX_RUN_SECONDS", str(25 * 60)))
DISK_SWEEP_PCT = int(os.environ.get("DISK_SWEEP_PCT", "88"))
MIN_RELAY_MEM_MB = int(os.environ.get("MIN_RELAY_MEM_MB", "3000"))

ALLOWED_CATS = tuple(
    c.strip() for c in os.environ.get("ALLOWED_CATS", "影视,文化与政治,音乐").split(",") if c.strip()
)
RELAYS = [r.strip() for r in os.environ.get("EVAL_RELAYS", "eval_relay1,eval_relay2,eval_relay3").split(",") if r.strip()]
ACCOUNTS = [
    a.strip()
    for a in os.environ.get("CODEX_ACCOUNTS", os.environ.get("CODEX_HOME", os.path.expanduser("~/.codex"))).split(",")
    if a.strip()
]


def log(msg: str) -> None:
    ts = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    line = f"[{ts}] {msg}"
    print(line, flush=True)
    try:
        LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
        with LOG_PATH.open("a", encoding="utf-8") as f:
            f.write(line + "\n")
    except Exception:
        pass


def get_mem_avail_mb() -> int:
    try:
        with open("/proc/meminfo", encoding="utf-8") as f:
            for line in f:
                if line.startswith("MemAvailable:"):
                    return int(line.split()[1]) // 1024
    except Exception:
        pass
    return 99999


def is_failover_active() -> tuple[bool, str]:
    if FORCE_FLAG.exists():
        return True, "force_codex_takeover.flag present (Codex Primary Mode)"
    if not HB_PATH.exists():
        return True, "heartbeat missing"
    age = time.time() - HB_PATH.stat().st_mtime
    if age >= STALE_SECONDS:
        return True, f"heartbeat stale ({int(age)}s >= {STALE_SECONDS}s)"
    return False, f"orchestrator alive (hb age={int(age)}s)"


def get_cat(path: str) -> str:
    bn = os.path.basename(str(path))
    if bn.startswith("reviewer_") and len(bn.split("_")) > 1:
        return bn.split("_")[1]
    return "UNKNOWN"


def get_active_cmdlines() -> str:
    if not os.path.isdir("/proc"):
        return ""
    my_pid = str(os.getpid())
    out = []
    for pid in os.listdir("/proc"):
        if not pid.isdigit() or pid == my_pid:
            continue
        try:
            c = open(f"/proc/{pid}/cmdline", "rb").read().replace(b"\x00", b" ").decode("utf-8", "ignore")
            if c:
                out.append(c)
        except Exception:
            pass
    return "\n".join(out)


def count_active_eval_workers() -> int:
    all_cmds = get_active_cmdlines()
    return sum(1 for line in all_cmds.splitlines() if "workflow.py start" in line or "workflow.py resume" in line)


def read_pool() -> dict:
    if not POOL_PATH.is_file():
        return {"items": []}
    POOL_LOCK.parent.mkdir(parents=True, exist_ok=True)
    with open(POOL_LOCK, "w") as lf:
        fcntl.flock(lf, fcntl.LOCK_SH)
        return json.loads(POOL_PATH.read_text(encoding="utf-8"))


def find_result_zip(tag: str, sha8: str) -> str | None:
    if not RES_DIR.is_dir():
        return None
    for fn in sorted(os.listdir(RES_DIR)):
        if not fn.endswith("_results.zip"):
            continue
        if (tag and re.search(rf"(?<![A-Za-z0-9_]){re.escape(tag)}(?![A-Za-z0-9])", fn)) or (sha8 and sha8 in fn):
            return str(RES_DIR / fn)
    return None


def ensure_relays_fed() -> None:
    mem_mb = get_mem_avail_mb()
    if mem_mb < MIN_RELAY_MEM_MB:
        log(f"RELAY_GUARD: MemAvailable={mem_mb} MiB < {MIN_RELAY_MEM_MB}, skipping relay refill")
        return
    if count_active_eval_workers() >= len(RELAYS):
        return

    try:
        tmux_out = subprocess.check_output("tmux ls 2>/dev/null || true", shell=True, text=True)
    except Exception:
        tmux_out = ""
    live_sessions = {line.split(":")[0].strip() for line in tmux_out.splitlines() if ":" in line}
    idle_names = [r for r in RELAYS if r not in live_sessions]
    if not idle_names:
        return

    all_cmds = get_active_cmdlines()
    res_txt = "\n".join(os.listdir(RES_DIR)) if RES_DIR.is_dir() else ""
    job_shas: set[str] = set()
    partial_resumables: list[tuple[str, str]] = []
    pool = read_pool()
    active_assigned_shas = {
        str(it.get("sha256", ""))[:8]: str(it.get("tag", ""))
        for it in pool.get("items", [])
        if it.get("lane") == "local_eval"
        and it.get("status") == "assigned_local"
        and (not ALLOWED_CATS or get_cat(it.get("path", "")) in ALLOWED_CATS)
        and it.get("sha256")
    }

    if JOBS_DIR.is_dir():
        for jn in sorted(os.listdir(JOBS_DIR)):
            jp = JOBS_DIR / jn
            jj = jp / "job.json"
            if not jj.is_file():
                continue
            try:
                jd = json.loads(jj.read_text(encoding="utf-8"))
                s = str(jd.get("input_sha256") or jd.get("source_sha256") or "")[:8]
                if s:
                    job_shas.add(s)
                if jd.get("state") == "partial" and s in active_assigned_shas and (jn not in all_cmds) and (jn not in res_txt):
                    if not (jp / ".validation.lock").exists() and not (jp / "run" / ".validation.lock").exists():
                        partial_resumables.append((active_assigned_shas[s], jn))
            except Exception:
                pass

    while idle_names and partial_resumables:
        r = idle_names.pop(0)
        tag, jid = partial_resumables.pop(0)
        log_f = VQA_ROOT / "logs" / f"eval_resume_{tag}.log"
        log_f.parent.mkdir(parents=True, exist_ok=True)
        cmd = (
            f'tmux new-session -d -s {r} '
            f'"cd {VAL_ROOT} && umask 002 && {VENV_PY} -X utf8 -u workflow.py resume {jid} >> {log_f} 2>&1"'
        )
        subprocess.run(cmd, shell=True, check=False)
        log(f"RELAY_RESUME: started {r} resuming {tag} ({jid})")


def safe_disk_sweep() -> None:
    usage = shutil.disk_usage(VQA_ROOT)
    pct = int(usage.used * 100 / max(1, usage.total))
    if pct < DISK_SWEEP_PCT:
        return
    pool = read_pool()
    delivered = {it.get("tag") for it in pool.get("items", []) if it.get("status") == "delivered_local"}
    all_cmds = get_active_cmdlines()
    reclaimed = 0

    if STAGING_DIR.is_dir():
        for name in sorted(os.listdir(STAGING_DIR)):
            full = STAGING_DIR / name
            if not full.is_dir() or (name in all_cmds):
                continue
            tp = name.split("__")[0]
            if any(tp == dt or tp.startswith(dt + "_") for dt in delivered):
                reclaimed += sum(f.stat().st_size for f in full.rglob("*") if f.is_file())
                shutil.rmtree(full)

    res_txt = "\n".join(os.listdir(RES_DIR)) if RES_DIR.is_dir() else ""
    now_ts = time.time()
    if JOBS_DIR.is_dir():
        for jn in sorted(os.listdir(JOBS_DIR)):
            jp = JOBS_DIR / jn
            if not jp.is_dir() or jn.startswith(".") or (jn in all_cmds) or (jn not in res_txt):
                continue
            if (jp / ".validation.lock").exists() or (jp / "run" / ".validation.lock").exists():
                continue
            if (now_ts - jp.stat().st_mtime) < 120:
                continue
            for sub in ("received", "review", "run"):
                sp = jp / sub
                if sp.is_dir():
                    reclaimed += sum(f.stat().st_size for f in sp.rglob("*") if f.is_file())
                    shutil.rmtree(sp)

    if RCLONE_REMOTE and DELIV_DIR.is_dir() and any(DELIV_DIR.iterdir()):
        try:
            out = subprocess.check_output(["rclone", "lsl", RCLONE_REMOTE], text=True, timeout=150)
            gd_map = {}
            for line in out.splitlines():
                parts = line.strip().split(None, 3)
                if len(parts) == 4:
                    gd_map[parts[3]] = int(parts[0])
            for fp in sorted(DELIV_DIR.iterdir()):
                if not fp.is_file() or (fp.name in all_cmds):
                    continue
                sz = fp.stat().st_size
                if gd_map.get(fp.name) == sz:
                    fp.unlink()
                    reclaimed += sz
        except Exception as e:
            log(f"DISK_SWEEP: rclone skip: {e}")

    if reclaimed > 0:
        log(f"DISK_SWEEP: disk was {pct}%, reclaimed {reclaimed / (1024**3):.2f} GiB safely")


def prestage_one_pack(tag: str, res_zip: str, src_path: str = "") -> str | None:
    def find_sdir() -> str | None:
        if not STAGING_DIR.is_dir():
            return None
        for d in sorted(os.listdir(STAGING_DIR)):
            full = STAGING_DIR / d
            if d.startswith(tag + "__") and full.is_dir():
                return str(full)
        return None

    sdir = find_sdir()
    if sdir:
        zero_jpgs = [str(p) for p in Path(sdir).rglob("*.jpg") if p.stat().st_size == 0]
        if zero_jpgs:
            log(f"PRESTAGE: removing corrupted staging dir with {len(zero_jpgs)} zero-byte JPGs: {sdir}")
            shutil.rmtree(sdir)
            sdir = None

    if not sdir or not os.path.isfile(os.path.join(sdir, "prep_summary.json")):
        prep_script = VQA_ROOT / "scripts" / "pi_batch_prepare.py"
        if not prep_script.is_file():
            return sdir
        log(f"PRESTAGE: running pi_batch_prepare.py for {tag} ({os.path.basename(res_zip)})")
        cmd = [
            VENV_PY, str(prep_script), res_zip,
            "--out-dir", str(STAGING_DIR), "--workers", "1", "--sheet-workers", "2", "--skip-existing",
        ]
        if src_path and os.path.isdir(os.path.dirname(src_path)):
            cmd += ["--sources", os.path.dirname(src_path)]
        p = subprocess.run(cmd, cwd=str(VQA_ROOT), text=True, capture_output=True, timeout=600)
        log(f"PRESTAGE: {tag} rc={p.returncode}")
        sdir = find_sdir()
    return sdir


def run_codex_with_stall_watchdog(cmd: list[str], env: dict, run_log: Path, codex_home: str) -> tuple[int, str]:
    with run_log.open("a", encoding="utf-8") as lf:
        lf.write(f"\n=== TRY CODEX_HOME={codex_home} ({datetime.now(timezone.utc).isoformat()}) ===\n")
        lf.flush()
        proc = subprocess.Popen(cmd, env=env, stdout=lf, stderr=subprocess.STDOUT, start_new_session=True)
        t0 = time.time()
        last_size = run_log.stat().st_size
        last_growth = t0
        while True:
            rc = proc.poll()
            if rc is not None:
                return rc, "exited"
            now = time.time()
            cur_size = run_log.stat().st_size
            if cur_size > last_size:
                last_size = cur_size
                last_growth = now
            if (now - last_growth) >= STALL_TIMEOUT:
                log(f"WATCHDOG: killing stalled codex exec (idle {int(now - last_growth)}s)")
                try:
                    os.killpg(os.getpgid(proc.pid), signal.SIGTERM)
                    time.sleep(3)
                    if proc.poll() is None:
                        os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
                except Exception:
                    pass
                return -9, "stalled"
            if (now - t0) >= MAX_RUN_SECONDS:
                log(f"WATCHDOG: killing codex exec exceeding max {MAX_RUN_SECONDS}s")
                try:
                    os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
                except Exception:
                    pass
                return -15, "max_timeout"
            time.sleep(15)


def run_codex_cli_cycle() -> bool:
    if "codex_failover_runbook" in get_active_cmdlines():
        log("CODEX_CYCLE: another guard `codex exec` already running, skipping")
        return False

    pool = read_pool()
    pending_pi = []
    for it in pool.get("items", []):
        if it.get("lane") == "local_eval" and it.get("status") == "assigned_local":
            if ALLOWED_CATS and get_cat(it.get("path", "")) not in ALLOWED_CATS:
                continue
            tag = str(it.get("tag", ""))
            sha8 = str(it.get("sha256", ""))[:8]
            rz = find_result_zip(tag, sha8)
            if rz:
                pending_pi.append((tag, rz, it.get("path", "")))

    if not pending_pi:
        log("CODEX_CYCLE: idle (0 pending_pi)")
        return False

    tag, rz, src_path = pending_pi[0]
    sdir = prestage_one_pack(tag, rz, src_path)
    prompt = (
        f"Read {RUNBOOK_PATH} and process ONLY THIS ONE finished pack end-to-end: "
        f"tag={tag}, results_zip={rz}, staging_dir={sdir}, source_zip={src_path}. "
        f"Steps: (1) Check state in results_zip (if result_fail -> mark result_fail_too_easy with flock & exit; if result_pass -> continue). "
        f"(2) NEVER use rm -rf (use Python shutil.rmtree). Genuinely inspect the non-empty contact sheets in staging_dir "
        f"(at most 3-4 images per turn, resize wide sheets to <=1280px) for silent-visual QC audit; write genuine language-review.json & decisions.jsonl, "
        f"run tapflow.py finalize. (3) If not_passed -> preserve qc-report.md and mark pi_rejected_needs_fix with flock; "
        f"if passed -> complete Stage-2 scores.xlsx review, run Gate 1 & Gate 2 checks, pack delivery ZIP, upload & verify byte size, "
        f"and atomically update supply_pool.json status='delivered_local' with flock. "
        f"(4) Update {SUMMARY_PATH} and exit immediately."
    )

    CODEX_LOG_DIR.mkdir(parents=True, exist_ok=True)
    ts = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
    run_log = CODEX_LOG_DIR / f"worker_{ts}.log"

    for codex_home in ACCOUNTS:
        if not os.path.isdir(codex_home):
            continue
        env = os.environ.copy()
        env["CODEX_HOME"] = codex_home
        cmd = [
            CODEX_BIN, "exec",
            "--dangerously-bypass-approvals-and-sandbox",
            "--skip-git-repo-check",
            "--color", "never",
            "-C", str(VQA_ROOT),
            prompt,
        ]
        log(f"CODEX_CYCLE: launching ({os.path.basename(codex_home)}, single_pi={tag}) -> {run_log}")
        rc, why = run_codex_with_stall_watchdog(cmd, env, run_log, codex_home)
        log(f"CODEX_CYCLE: finished rc={rc} why={why}")
        body = run_log.read_text(encoding="utf-8", errors="ignore")[-3000:].lower()
        if rc == 0 and ("at capacity" not in body) and ("usage limit" not in body):
            return True
    return True


def main() -> None:
    log("CODEX_FAILOVER_GUARD_STARTED")
    while True:
        try:
            active, reason = is_failover_active()
            if not active:
                log(f"DORMANT: {reason}")
                time.sleep(10 * 60)
                continue
            log(f"ACTIVE: {reason}")
            ensure_relays_fed()
            safe_disk_sweep()
            had_work = run_codex_cli_cycle()
            time.sleep(60 if had_work else 5 * 60)
        except Exception as e:
            log(f"ERROR: {e}")
            time.sleep(3 * 60)


if __name__ == "__main__":
    main()
