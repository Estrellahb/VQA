#!/usr/bin/env python3
"""Mark 086, 090, 091, 094, 098 as SKIPPED_HANDED_TO_GEMINI so Astra QC never re-runs them."""
import datetime as dt
import json
import os
from local_config import STATE_FILE
SKIP_VIDS = ("086", "090", "091", "094", "098")
NOW = dt.datetime.now(dt.timezone(dt.timedelta(hours=8))).isoformat(timespec="seconds")

state = json.loads(STATE_FILE.read_text(encoding="utf-8"))
updated = []
for v in SKIP_VIDS:
    entry = state.get("videos", {}).get(v)
    if entry:
        entry["status"] = "SKIPPED_HANDED_TO_GEMINI"
        entry["error"] = None
        entry["reported_to_coordinator"] = True
        entry["skipped_at"] = NOW
        entry["skip_reason"] = "Already completed R2 & handed to Gemini (086/091/098 result_pass archived; 090/094 wrapping up on Gemini); skipped per 01:42 CST coordinator directive to save Pro Codex quota."
        updated.append(v)

# Also clear stale PAUSED_QUOTA_EXHAUSTED error label on remaining QUEUED items so state is clean
cleared = []
for v, entry in state.get("videos", {}).items():
    if entry.get("status") == "QUEUED" and entry.get("error"):
        entry["error"] = None
        cleared.append(v)

state["updated_at"] = NOW
tmp = STATE_FILE.with_suffix(".json.tmp")
tmp.write_text(json.dumps(state, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
os.replace(tmp, STATE_FILE)
print("MARKED_SKIPPED:", updated)
print("CLEARED_QUEUED_ERR:", len(cleared))
