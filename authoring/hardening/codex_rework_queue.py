#!/usr/bin/env python3
"""
Sequential 1-pack-per-invocation Codex CLI rework & hardening runner with stall watchdog.

Reads a JSON task manifest (list of `{tag, orig_tag, category, brief, section, out_zip}`),
runs one bounded `codex exec` session per pack, independently verifies each output ZIP via
`validation/receive.py`, and atomically registers verified packs into `supply_pool.json` + eval queue.
"""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
import fcntl
import hashlib
import json
import os
from pathlib import Path
import shutil
import signal
import subprocess
import sys
import time

VQA_ROOT = Path(os.environ.get("VQA_ROOT", str(Path(__file__).resolve().parents[2])))
VAL_ROOT = Path(os.environ.get("VAL_WORKFLOW_ROOT", str(VQA_ROOT / "VideoQA_Validation_Workflow")))
VENV_PY = os.environ.get("VQA_PYTHON", sys.executable)
RECEIVE_PY = str(VAL_ROOT / "validation" / "receive.py")
CODEX_BIN = os.environ.get("CODEX_BIN", "codex")

POOL_PATH = Path(os.environ.get("SUPPLY_POOL_PATH", str(VQA_ROOT / "registry" / "supply_pool.json")))
POOL_LOCK = Path(os.environ.get("SUPPLY_POOL_LOCK", str(VQA_ROOT / "registry" / "supply_pool.lock")))
QUEUE_PATH = Path(os.environ.get("EVAL_QUEUE_PATH", str(VQA_ROOT / "eval_queue.json")))
LOG_DIR = Path(os.environ.get("REWORK_LOG_DIR", str(VQA_ROOT / "logs" / "rework_runs")))
SUMMARY_PATH = Path(os.environ.get("REWORK_QUEUE_SUMMARY", str(VQA_ROOT / "logs" / "rework_queue_summary.json")))

STALL_TIMEOUT = int(os.environ.get("STALL_TIMEOUT", "420"))
MAX_RUN_SECONDS = int(os.environ.get("MAX_RUN_SECONDS", str(25 * 60)))
ACCOUNTS = [
    a.strip()
    for a in os.environ.get("CODEX_ACCOUNTS", os.environ.get("CODEX_HOME", os.path.expanduser("~/.codex"))).split(",")
    if a.strip()
]


def log(msg: str) -> None:
    ts = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    print(f"[{ts}] {msg}", flush=True)


def sha256_file(path: str | Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for ch in iter(lambda: f.read(1048576), b""):
            h.update(ch)
    return h.hexdigest()


def verify_via_receive(zip_path: str | Path, tag: str) -> tuple[bool, str]:
    tmp_out = Path(f"/tmp/vqa_recv_queue_{tag}_{os.getpid()}")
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
        for it in pool.get("items", []):
            if task.get("orig_tag") and it.get("tag") == task["orig_tag"]:
                it["superseded_by"] = tag
        if tag not in existing_tags:
            pool["items"].append(
                {
                    "tag": tag,
                    "lane": "remote_pool",
                    "status": "ready",
                    "category": task["category"],
                    "path": zpath,
                    "sha256": sha,
                    "reworked_from": task.get("orig_tag", ""),
                    "added_at": datetime.now(timezone.utc).isoformat(),
                }
            )
        tmp = POOL_PATH.with_suffix(".tmp")
        tmp.write_text(json.dumps(pool, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        os.replace(tmp, POOL_PATH)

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


def run_codex_single(task: dict) -> dict:
    tag = task["tag"]
    run_log = LOG_DIR / f"{tag}.log"
    prompt = (
        f"Read {task['brief']} and execute ONLY THIS ONE PACK: {task['section']}. "
        f"Target output ZIP: {task['out_zip']}. "
        f"Rules: (1) NEVER use rm -rf (use Python shutil.rmtree). "
        f"(2) Visually inspect the frames cleanly (<=3 images per turn). "
        f"(3) Edit BOTH Chinese & English in questions.bilingual.json, regenerate exact English questions.json, "
        f"update audit.production.json rubrics & ALL content/language/rubric hash bindings expected by VideoQA_Validation_Workflow/validation/receive.py, "
        f"rebuild review.html & review_manifest.json, and write ONLY {task['out_zip']} (preserving original video.mp4 unchanged, NEVER modifying source files). "
        f"(4) Test {task['out_zip']} with `{VENV_PY} -X utf8 {RECEIVE_PY} {task['out_zip']} --output /tmp/chk_{tag}` (confirm rc=0, then delete /tmp/chk_{tag}). "
        f"(5) Do NOT touch supply_pool.json or eval_queue.json (the outer script registers it automatically). Exit once verified!"
    )

    candidates = [a for a in ACCOUNTS if os.path.isdir(a)] or ACCOUNTS
    for attempt, codex_home in enumerate(candidates, 1):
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
        log(f"[{tag}] attempt {attempt} with {os.path.basename(codex_home)} -> {run_log}")
        with run_log.open("a", encoding="utf-8") as lf:
            lf.write(f"\n=== ATTEMPT {attempt} CODEX_HOME={codex_home} ({datetime.now(timezone.utc).isoformat()}) ===\n")
            lf.flush()
            proc = subprocess.Popen(cmd, env=env, stdout=lf, stderr=subprocess.STDOUT, start_new_session=True)
            t0 = time.time()
            last_sz = run_log.stat().st_size
            last_growth = t0
            while proc.poll() is None:
                time.sleep(15)
                now = time.time()
                cur_sz = run_log.stat().st_size
                if cur_sz > last_sz:
                    last_sz = cur_sz
                    last_growth = now
                if (now - last_growth) >= STALL_TIMEOUT:
                    log(f"[{tag}] WATCHDOG killing stalled codex (idle {int(now - last_growth)}s)")
                    try:
                        os.killpg(os.getpgid(proc.pid), signal.SIGTERM)
                        time.sleep(3)
                        if proc.poll() is None:
                            os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
                    except Exception:
                        pass
                    break
                if (now - t0) >= MAX_RUN_SECONDS:
                    log(f"[{tag}] WATCHDOG max timeout")
                    try:
                        os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
                    except Exception:
                        pass
                    break

        if os.path.isfile(task["out_zip"]):
            ok, msg = verify_via_receive(task["out_zip"], tag)
            log(f"[{tag}] independent receive.py ok={ok}")
            if ok:
                sha = register_verified_pack(task)
                return {"status": "verified_and_registered", "sha256": sha, "out_zip": task["out_zip"]}
            log(f"[{tag}] receive.py failed: {msg}")
    return {"status": "failed", "out_zip": task["out_zip"]}


def main() -> None:
    parser = argparse.ArgumentParser(description="Sequential 1-pack-per-invocation Codex CLI rework runner.")
    parser.add_argument("--tasks", type=Path, required=True, help="JSON file containing a list of rework/hardening task specs")
    args = parser.parse_args()

    LOG_DIR.mkdir(parents=True, exist_ok=True)
    SUMMARY_PATH.parent.mkdir(parents=True, exist_ok=True)
    tasks = json.loads(args.tasks.read_text(encoding="utf-8"))
    summary = {"updated_at": "", "results": {}}
    if SUMMARY_PATH.is_file():
        try:
            summary = json.loads(SUMMARY_PATH.read_text(encoding="utf-8"))
        except Exception:
            pass

    for task in tasks:
        tag = task["tag"]
        if summary.get("results", {}).get(tag, {}).get("status") == "verified_and_registered":
            log(f"[{tag}] already verified_and_registered, skipping")
            continue
        res = run_codex_single(task)
        summary.setdefault("results", {})[tag] = res
        summary["updated_at"] = datetime.now(timezone.utc).isoformat()
        SUMMARY_PATH.write_text(json.dumps(summary, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        log(f"[{tag}] DONE -> {res['status']}")


if __name__ == "__main__":
    main()
