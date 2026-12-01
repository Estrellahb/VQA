#!/usr/bin/env python3
"""Promote a recently completed R2 package (from pre-upgrade runner) to Plan C+ NEEDS_SURGICAL_R3 and snapshot R2 questions."""
import fcntl
import json
import os
import sys
import zipfile
from pathlib import Path

from local_config import ASTRA_ROOT, STATE_FILE, STATE_LOCK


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
    for cand in sorted((r2_dir / "audit_run" / "work").rglob("questions.json")):
        try:
            doc = json.loads(cand.read_text(encoding="utf-8-sig"))
            qmap = extract_qmap_from_doc(doc)
            if len(qmap) >= 10:
                snap_path.write_text(json.dumps(qmap, ensure_ascii=False, indent=2, sort_keys=True) + "\n", encoding="utf-8")
                return f"from_work ({cand}, count={len(qmap)})"
        except Exception:
            pass
    vp = r2_dir / "astra_verdict.json"
    if vp.is_file():
        vd = json.loads(vp.read_text(encoding="utf-8"))
        zp = Path(vd.get("zip_path") or "")
        if zp.is_file():
            with zipfile.ZipFile(zp) as zf:
                qnames = [n for n in zf.namelist() if not n.startswith("__MACOSX/") and Path(n).name == "questions.json"]
                if len(qnames) == 1:
                    doc = json.loads(zf.read(qnames[0]).decode("utf-8-sig"))
                    qmap = extract_qmap_from_doc(doc)
                    snap_path.write_text(json.dumps(qmap, ensure_ascii=False, indent=2, sort_keys=True) + "\n", encoding="utf-8")
                    return f"from_zip ({zp}, count={len(qmap)})"
    return "NOT_FOUND"


def main():
    if len(sys.argv) < 3:
        print("Usage: promote_r3.py <vid> <qid1> [qid2 ...]", file=sys.stderr)
        sys.exit(2)
    vid = sys.argv[1].strip()
    qids = [q.strip() for q in sys.argv[2:] if q.strip()]
    snap_info = snapshot_r2_questions(vid)
    vp = ASTRA_ROOT / vid / "r2" / "astra_verdict.json"
    if vp.is_file():
        vd = json.loads(vp.read_text(encoding="utf-8"))
        vd["gate_status"] = "NEEDS_SURGICAL_R3"
        vd["surgical_r3_target_qids"] = qids
        vp.write_text(json.dumps(vd, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    with STATE_LOCK.open("w") as lf:
        fcntl.flock(lf, fcntl.LOCK_EX)
        try:
            state = json.loads(STATE_FILE.read_text(encoding="utf-8"))
            entry = state["videos"][vid]
            old_st = entry.get("status")
            entry["status"] = "NEEDS_SURGICAL_R3"
            entry["surgical_r3_target_qids"] = qids
            entry["reported_to_coordinator"] = True
            tmp = STATE_FILE.with_suffix(".json.tmp")
            tmp.write_text(json.dumps(state, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
            os.replace(tmp, STATE_FILE)
        finally:
            fcntl.flock(lf, fcntl.LOCK_UN)

    print(json.dumps({"vid": vid, "target_qids": qids, "snapshot": snap_info, "transition": f"{old_st} -> NEEDS_SURGICAL_R3"}, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
