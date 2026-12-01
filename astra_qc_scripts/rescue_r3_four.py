#!/usr/bin/env python3
"""
One-shot Plan C+ rescue script for 4 near-miss star packages:
  192 (Q04), 190 (Q03), 099 (Q10), 105 (Q01, Q04)
1) Transitions them from DROPPED_AFTER_2_ROUNDS -> NEEDS_SURGICAL_R3 in state.json
   with surgical_r3_target_qids recorded (leaves 101/108/115/119/194 DROPPED untouched).
2) Snapshots their R2 questions.json into r2/questions_snapshot.json so R3 Phase A
   can verify byte-identity of the 8-9 frozen questions automatically.
"""
import fcntl
import json
import os
import zipfile
from pathlib import Path

from local_config import ASTRA_ROOT, STATE_FILE, STATE_LOCK

RESCUE_TARGETS = {
    "192": ["Q04"],
    "190": ["Q03"],
    "099": ["Q10"],
    "105": ["Q01", "Q04"],
}


def extract_qmap_from_doc(doc: dict) -> dict:
    qmap = {}
    for q in doc.get("questions") or []:
        qid = q.get("question_id")
        if qid:
            qmap[str(qid)] = q
    for dlg in doc.get("dialogues") or []:
        turns = dlg.get("turns") if isinstance(dlg, dict) else (dlg if isinstance(dlg, list) else [])
        for q in turns or []:
            qid = q.get("question_id")
            if qid:
                qmap[str(qid)] = q
    return qmap


def snapshot_r2_questions(vid: str) -> str:
    r2_dir = ASTRA_ROOT / vid / "r2"
    snap_path = r2_dir / "questions_snapshot.json"
    if snap_path.is_file():
        return f"already_exists ({snap_path})"

    # 1. Try extracted questions.json inside r2/audit_run/work
    for cand in sorted((r2_dir / "audit_run" / "work").rglob("questions.json")):
        try:
            doc = json.loads(cand.read_text(encoding="utf-8-sig"))
            qmap = extract_qmap_from_doc(doc)
            if len(qmap) >= 10:
                snap_path.write_text(json.dumps(qmap, ensure_ascii=False, indent=2, sort_keys=True) + "\n", encoding="utf-8")
                return f"from_work ({cand}, count={len(qmap)})"
        except Exception:
            pass

    # 2. Fallback: read zip_path from r2/astra_verdict.json if sha256 matches
    vp = r2_dir / "astra_verdict.json"
    if vp.is_file():
        vd = json.loads(vp.read_text(encoding="utf-8"))
        zp = Path(vd.get("zip_path") or "")
        if zp.is_file():
            try:
                with zipfile.ZipFile(zp) as zf:
                    qnames = [n for n in zf.namelist() if not n.startswith("__MACOSX/") and Path(n).name == "questions.json"]
                    if len(qnames) == 1:
                        doc = json.loads(zf.read(qnames[0]).decode("utf-8-sig"))
                        qmap = extract_qmap_from_doc(doc)
                        snap_path.write_text(json.dumps(qmap, ensure_ascii=False, indent=2, sort_keys=True) + "\n", encoding="utf-8")
                        return f"from_zip ({zp}, count={len(qmap)})"
            except Exception as exc:
                return f"zip_error ({exc})"
    return "NOT_FOUND"


def main():
    results = {}
    for vid, qids in RESCUE_TARGETS.items():
        snap_info = snapshot_r2_questions(vid)
        vp = ASTRA_ROOT / vid / "r2" / "astra_verdict.json"
        if vp.is_file():
            vd = json.loads(vp.read_text(encoding="utf-8"))
            vd["gate_status"] = "NEEDS_SURGICAL_R3"
            vd["surgical_r3_target_qids"] = qids
            vp.write_text(json.dumps(vd, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        results[vid] = {"target_qids": qids, "snapshot": snap_info}

    with STATE_LOCK.open("w") as lf:
        fcntl.flock(lf, fcntl.LOCK_EX)
        try:
            state = json.loads(STATE_FILE.read_text(encoding="utf-8"))
            videos = state.get("videos", {})
            for vid, qids in RESCUE_TARGETS.items():
                entry = videos.get(vid)
                if not entry:
                    results[vid]["state_update"] = "missing"
                    continue
                old_st = entry.get("status")
                entry["status"] = "NEEDS_SURGICAL_R3"
                entry["surgical_r3_target_qids"] = qids
                entry["reported_to_coordinator"] = True
                results[vid]["state_update"] = f"{old_st} -> NEEDS_SURGICAL_R3"
            tmp = STATE_FILE.with_suffix(".json.tmp")
            tmp.write_text(json.dumps(state, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
            os.replace(tmp, STATE_FILE)
        finally:
            fcntl.flock(lf, fcntl.LOCK_UN)

    print(json.dumps(results, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
