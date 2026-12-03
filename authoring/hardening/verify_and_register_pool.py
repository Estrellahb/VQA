#!/usr/bin/env python3
"""
Independently verify built hardened/reworked `_v2.zip` packages via official `validation/receive.py`
in `/tmp` (fast, zero persistent workspace bloat) and atomically register verified packs into
`supply_pool.json` (`flock`) + `eval_queue.json` + `rework_pool_summary.json`.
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
import subprocess
import sys

VQA_ROOT = Path(os.environ.get("VQA_ROOT", str(Path(__file__).resolve().parents[2])))
VAL_ROOT = Path(os.environ.get("VAL_WORKFLOW_ROOT", str(VQA_ROOT / "VideoQA_Validation_Workflow")))
VENV_PY = os.environ.get("VQA_PYTHON", sys.executable)
RECEIVE_PY = str(VAL_ROOT / "validation" / "receive.py")
POOL_PATH = Path(os.environ.get("SUPPLY_POOL_PATH", str(VQA_ROOT / "registry" / "supply_pool.json")))
POOL_LOCK = Path(os.environ.get("SUPPLY_POOL_LOCK", str(VQA_ROOT / "registry" / "supply_pool.lock")))
QUEUE_PATH = Path(os.environ.get("EVAL_QUEUE_PATH", str(VQA_ROOT / "eval_queue.json")))
POOL_SUMMARY = Path(os.environ.get("REWORK_SUMMARY_PATH", str(VQA_ROOT / "logs" / "rework_pool_summary.json")))


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for ch in iter(lambda: f.read(1048576), b""):
            h.update(ch)
    return h.hexdigest()


def verify_via_receive(zip_path: Path, tag: str) -> tuple[bool, str]:
    out_dir = Path(f"/tmp/vqa_recv_verify_{tag}_{os.getpid()}")
    if out_dir.exists():
        shutil.rmtree(out_dir, ignore_errors=True)
    try:
        p = subprocess.run(
            [VENV_PY, "-X", "utf8", RECEIVE_PY, str(zip_path), "--output", str(out_dir)],
            cwd=str(VAL_ROOT),
            text=True,
            capture_output=True,
            timeout=120,
        )
        return p.returncode == 0, (p.stdout + p.stderr)[-400:]
    finally:
        shutil.rmtree(out_dir, ignore_errors=True)


def register_pack(tag: str, cat: str, zpath: Path, kind: str, lane: str) -> str:
    sha = sha256_file(zpath)
    POOL_LOCK.parent.mkdir(parents=True, exist_ok=True)
    with open(POOL_LOCK, "w") as lf:
        fcntl.flock(lf, fcntl.LOCK_EX)
        pool = json.loads(POOL_PATH.read_text(encoding="utf-8")) if POOL_PATH.is_file() else {"items": []}
        existing = {it.get("tag") for it in pool.get("items", [])}
        if tag not in existing:
            pool["items"].append(
                {
                    "tag": tag,
                    "lane": lane,
                    "status": "ready" if lane == "remote_pool" else "assigned_local",
                    "category": cat,
                    "path": str(zpath),
                    "sha256": sha,
                    "rework_kind": kind,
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
                    "category": cat,
                    "path": str(zpath),
                    "zip_path": str(zpath),
                    "sha256": sha,
                    "priority": "P0",
                }
            )
            tmpq = QUEUE_PATH.with_suffix(".tmp")
            tmpq.write_text(json.dumps(q, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
            os.replace(tmpq, QUEUE_PATH)
    return sha


def main() -> None:
    parser = argparse.ArgumentParser(description="Verify hardened/reworked ZIPs via receive.py and register into pool.")
    parser.add_argument("--scan-dir", type=Path, action="append", required=True, help="Directory containing hardened *.zip files")
    parser.add_argument("--kind", default="harden", help="Rework kind tag (e.g., harden, pi_fix)")
    parser.add_argument("--lane", choices=("local_eval", "remote_pool"), default="local_eval")
    parser.add_argument("--default-category", default="General")
    args = parser.parse_args()

    POOL_SUMMARY.parent.mkdir(parents=True, exist_ok=True)
    summary = json.loads(POOL_SUMMARY.read_text(encoding="utf-8")) if POOL_SUMMARY.is_file() else {"tasks": {}}
    verified_now = []
    failed_now = []

    for dp in args.scan_dir:
        if not dp.is_dir():
            continue
        for zp in sorted(dp.glob("*.zip")):
            if zp.stat().st_size < 100_000:
                continue
            bn = zp.stem
            parts = bn.split("_", 2)
            cat = parts[1] if len(parts) >= 3 and parts[0] == "reviewer" else args.default_category
            tag = parts[2] if len(parts) >= 3 and parts[0] == "reviewer" else bn
            ok, msg = verify_via_receive(zp, tag)
            if ok:
                sha = register_pack(tag, cat, zp, args.kind, args.lane)
                summary.setdefault("tasks", {})[tag] = {
                    "status": "verified_and_registered",
                    "kind": args.kind,
                    "category": cat,
                    "sha256": sha,
                    "out_zip": str(zp),
                    "verified_at": datetime.now(timezone.utc).isoformat(),
                }
                verified_now.append((tag, cat, round(zp.stat().st_size / (1024 * 1024), 1)))
            else:
                failed_now.append((tag, msg.strip().splitlines()[-1] if msg.strip() else "err"))

    summary["updated_at"] = datetime.now(timezone.utc).isoformat()
    tmp_s = POOL_SUMMARY.with_suffix(".tmp")
    tmp_s.write_text(json.dumps(summary, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp_s, POOL_SUMMARY)

    print(f"=== VERIFIED & REGISTERED VIA receive.py: {len(verified_now)} PACKS ===")
    for x in verified_now:
        print("  OK:", x)
    if failed_now:
        print(f"=== FAILED receive.py: {len(failed_now)} PACKS ===")
        for x in failed_now:
            print("  FAIL:", x)


if __name__ == "__main__":
    main()
