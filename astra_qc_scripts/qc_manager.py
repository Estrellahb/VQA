#!/usr/bin/env python3
"""
Astra QC Queue & Dashboard Manager.
Manages local ASTRA_ROOT/state.json, dispatches up to N concurrent `astra-qc-<vid>` tmux sessions as current user,
re-queues R1/R2 revised packages, and reports newly finished verdicts for coordinator sync.
"""
import argparse
import datetime as dt
import fcntl
import hashlib
import json
import os
import subprocess
import sys
from pathlib import Path

from local_config import ASTRA_ROOT, LAUNCHER, RESULTS_FOR_REVIEW, STATE_FILE, STATE_LOCK


def now_iso() -> str:
    return dt.datetime.now(dt.timezone(dt.timedelta(hours=8))).isoformat(timespec="seconds")


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def active_astra_sessions() -> list[str]:
    sessions = set()
    p = subprocess.run(["tmux", "list-sessions", "-F", "#{session_name}"], capture_output=True, text=True)
    if p.returncode == 0:
        for line in p.stdout.splitlines():
            s = line.strip()
            if s.startswith("astra-qc-"):
                sessions.add(s)
    return sorted(sessions)


def load_state() -> dict:
    if not STATE_FILE.exists():
        return {"updated_at": now_iso(), "videos": {}}
    return json.loads(STATE_FILE.read_text(encoding="utf-8"))


def save_state_locked(fn):
    ASTRA_ROOT.mkdir(parents=True, exist_ok=True)
    with STATE_LOCK.open("w") as lf:
        fcntl.flock(lf, fcntl.LOCK_EX)
        try:
            state = load_state()
            result = fn(state)
            state["updated_at"] = now_iso()
            tmp = STATE_FILE.with_suffix(".json.tmp")
            tmp.write_text(json.dumps(state, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
            os.replace(tmp, STATE_FILE)
            return result
        finally:
            fcntl.flock(lf, fcntl.LOCK_UN)


def cmd_enqueue(vids: list[str]) -> None:
    def _do(state):
        videos = state.setdefault("videos", {})
        added, skipped, missing = [], [], []
        for v in vids:
            v = v.strip()
            if not v:
                continue
            cz = RESULTS_FOR_REVIEW / v / "case" / f"{v}_VideoQA.zip"
            if not cz.is_file():
                missing.append(v)
                continue
            if v in videos:
                skipped.append(v)
                continue
            videos[v] = {
                "video_id": v,
                "round": 0,
                "status": "QUEUED",
                "zip_path": str(cz),
                "queued_at": now_iso(),
                "reported_to_coordinator": False,
                "history": [],
            }
            added.append(v)
        return added, skipped, missing
    added, skipped, missing = save_state_locked(_do)
    print(json.dumps({"added": added, "skipped": skipped, "missing": missing}, ensure_ascii=False))


def cmd_requeue(vid: str, round_num: int, force: bool = False) -> None:
    cz = RESULTS_FOR_REVIEW / vid / "case" / f"{vid}_VideoQA.zip"
    if not cz.is_file():
        print(f"[ERROR] zip not found: {cz}", file=sys.stderr)
        sys.exit(2)
    new_sha = sha256_file(cz)

    def _do(state):
        videos = state.setdefault("videos", {})
        entry = videos.get(vid)
        if not entry:
            raise ValueError(f"vid {vid} not in state.json")
        old_sha = entry.get("zip_sha256")
        if old_sha == new_sha and not force:
            raise ValueError(f"vid {vid} zip sha256 unchanged ({new_sha[:12]}); refusing duplicate round {round_num}")
        entry["round"] = round_num
        entry["status"] = "QUEUED"
        entry["zip_path"] = str(cz)
        entry["zip_sha256_next"] = new_sha
        entry["queued_at"] = now_iso()
        entry["reported_to_coordinator"] = False
        entry["error"] = None
        return entry

    entry = save_state_locked(_do)
    print(json.dumps({"requeued": vid, "round": round_num, "new_sha256": new_sha[:12]}, ensure_ascii=False))


def cmd_dispatch(max_concurrency: int) -> None:
    active = active_astra_sessions()
    active_vids = {s.removeprefix("astra-qc-") for s in active}
    slots = max(0, max_concurrency - len(active))

    state = load_state()
    videos = state.get("videos", {})

    # Reconcile stale RUNNING entries whose tmux session exited without updating state
    stale = []
    for vid, info in videos.items():
        if info.get("status") == "RUNNING" and vid not in active_vids:
            stale.append(vid)

    # Optional hold on new round=2 dispatches + priority ordering
    rt_cfg_path = ASTRA_ROOT / "runtime_config.json"
    hold_r2 = False
    priority_vids: list[str] = []
    if rt_cfg_path.is_file():
        try:
            rt_cfg = json.loads(rt_cfg_path.read_text(encoding="utf-8"))
            hold_r2 = bool(rt_cfg.get("hold_round2_dispatch", False))
            priority_vids = [str(x) for x in (rt_cfg.get("priority_vids") or [])]
        except Exception:
            hold_r2 = False
            priority_vids = []
    prio_rank = {v: i for i, v in enumerate(priority_vids)}

    # Pick QUEUED videos in deterministic order (R2 > R1 > R0, then priority_vids, then numeric vid)
    queued = [
        (-int(info.get("round", 0)), prio_rank.get(vid, 999999), int(vid) if vid.isdigit() else 999999, vid, int(info.get("round", 0)))
        for vid, info in videos.items()
        if info.get("status") == "QUEUED" and vid not in active_vids and not (hold_r2 and int(info.get("round", 0)) >= 2)
    ]
    queued.sort()
    to_launch = queued[:slots]
    launched = []
    for _, _, _, vid, rnd in to_launch:
        p = subprocess.run([str(LAUNCHER), vid, str(rnd)], capture_output=True, text=True)
        launched.append({"vid": vid, "round": rnd, "rc": p.returncode, "out": p.stdout.strip(), "err": p.stderr.strip()})

    print(json.dumps({
        "active_before": active,
        "max_concurrency": max_concurrency,
        "slots_available": slots,
        "stale_running": stale,
        "launched": launched,
    }, ensure_ascii=False, indent=2))


def cmd_status(mark_reported: list[str] | None = None) -> None:
    if mark_reported:
        def _mark(state):
            for v in mark_reported:
                if v in state.get("videos", {}):
                    state["videos"][v]["reported_to_coordinator"] = True
        save_state_locked(_mark)

    active = active_astra_sessions()
    state = load_state()
    videos = state.get("videos", {})
    counts = {}
    unreported = []
    for vid in sorted(videos.keys(), key=lambda x: (int(x) if x.isdigit() else 999999, x)):
        info = videos[vid]
        st = info.get("status", "UNKNOWN")
        counts[st] = counts.get(st, 0) + 1
        if st in ("ASTRA_QC_PASS", "NEEDS_HARDENING_R1", "NEEDS_HARDENING_R2", "NEEDS_SURGICAL_R3", "DROPPED_AFTER_2_ROUNDS", "DROPPED_AFTER_3_ROUNDS", "TIMEOUT", "ERROR") and not info.get("reported_to_coordinator"):
            unreported.append({
                "vid": vid,
                "round": info.get("round"),
                "status": st,
                "audit_63_pass": info.get("audit_63_pass"),
                "preflight_pass": info.get("preflight_pass"),
                "difficulty_pass": info.get("difficulty_pass"),
                "hard_ratio": info.get("hard_ratio"),
                "failed_count": info.get("failed_count"),
                "surgical_r3_target_qids": info.get("surgical_r3_target_qids"),
                "summary": info.get("summary") or info.get("error"),
                "verdict_path": info.get("verdict_path"),
                "report_path": info.get("report_path"),
            })
    print(json.dumps({
        "updated_at": state.get("updated_at"),
        "total_videos": len(videos),
        "counts": counts,
        "active_tmux": active,
        "unreported_results": unreported,
    }, ensure_ascii=False, indent=2))


def main():
    parser = argparse.ArgumentParser(description="Astra QC queue & dashboard manager")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_enq = sub.add_parser("enqueue")
    p_enq.add_argument("vids", nargs="+")

    p_req = sub.add_parser("requeue")
    p_req.add_argument("--vid", required=True)
    p_req.add_argument("--round", type=int, required=True)
    p_req.add_argument("--force", action="store_true")

    p_disp = sub.add_parser("dispatch")
    p_disp.add_argument("--max-concurrency", type=int, default=4)

    p_st = sub.add_parser("status")
    p_st.add_argument("--mark-reported", nargs="*", default=None)

    args = parser.parse_args()
    if args.cmd == "enqueue":
        cmd_enqueue(args.vids)
    elif args.cmd == "requeue":
        cmd_requeue(args.vid, args.round, args.force)
    elif args.cmd == "dispatch":
        cmd_dispatch(args.max_concurrency)
    elif args.cmd == "status":
        cmd_status(args.mark_reported)


if __name__ == "__main__":
    main()
