#!/usr/bin/env python3
"""Safely kill any leftover astra-qc-* tmux sessions and restore TIMEOUT/ERROR/RUNNING items back to QUEUED at their exact round."""
import json
import os
import subprocess

from local_config import CURRENT_USER, STATE_FILE

p = subprocess.run(["tmux", "list-sessions", "-F", "#{session_name}"], capture_output=True, text=True)
if p.returncode == 0:
    for line in p.stdout.splitlines():
        s = line.strip()
        if s.startswith("astra-qc-"):
            subprocess.run(["tmux", "kill-session", "-t", s], capture_output=True)
            print(f"KILLED {s} ({CURRENT_USER})")

if not STATE_FILE.is_file():
    print(f"STATE_FILE not found: {STATE_FILE}")
    raise SystemExit(0)

state = json.loads(STATE_FILE.read_text(encoding="utf-8"))
recovered = []
counts = {}
for vid, info in sorted(state.get("videos", {}).items()):
    if info.get("status") in ("ERROR", "TIMEOUT", "RUNNING"):
        prev = info.get("status")
        info["status"] = "QUEUED"
        info["timed_out"] = False
        info["timeout_kind"] = None
        info["error"] = f"RECOVERED_FROM_{prev}"
        info["reported_to_coordinator"] = True
        recovered.append((vid, info.get("round"), prev))
    st = info.get("status", "UNKNOWN")
    counts[st] = counts.get(st, 0) + 1

tmp = STATE_FILE.with_suffix(".json.tmp")
tmp.write_text(json.dumps(state, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
os.replace(tmp, STATE_FILE)

print("RECOVERED_TO_QUEUED:", recovered)
print("FINAL_COUNTS:", json.dumps(counts, ensure_ascii=False))
