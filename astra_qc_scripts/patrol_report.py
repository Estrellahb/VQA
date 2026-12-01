#!/usr/bin/env python3
"""
One-shot Astra QC patrol helper:
1. Optional --dispatch N (refills active tmux workers up to N)
2. Prints server load, RAM, active tmux, state counts, and concise diagnostics
   for all unreported results (or explicit --vids).
3. Optional --mark-reported to mark reported videos after inspection.
"""
import argparse
import json
import subprocess
import time
from pathlib import Path

from local_config import ASTRA_ROOT, DEFAULT_PROFILE, PYTHON_BIN, QC_MANAGER, RUNTIME_CONFIG, STATE_FILE, resolve_timeouts

QUOTA_PATTERNS = (
    "hit your usage limit",
    "insufficient_quota",
    "rate_limit_exceeded",
    "too many requests",
    "http 429",
    "status 429",
    "429 too many",
    "chatgpt.com/settings/usage",
)


def scan_quota_alerts(state: dict) -> list[dict]:
    alerts = []
    for vid, info in (state.get("videos") or {}).items():
        if info.get("status") not in ("RUNNING", "TIMEOUT", "ERROR"):
            continue
        rnd = info.get("round", 0)
        log_path = ASTRA_ROOT / vid / f"r{rnd}" / "logs" / "codex.log"
        if not log_path.is_file():
            continue
        try:
            txt = log_path.read_text(encoding="utf-8", errors="ignore")[-40000:]
        except Exception:
            continue
        low = txt.lower()
        hit = None
        for pat in QUOTA_PATTERNS:
            if pat in low:
                hit = pat
                break
        if hit:
            snippet = ""
            for line in txt.splitlines():
                if hit in line.lower():
                    snippet = line.strip()[:180]
                    break
            alerts.append({"vid": vid, "round": rnd, "status": info.get("status"), "pattern": hit, "snippet": snippet})
    return alerts


def scan_timeout_alerts(state: dict, idle_limit_sec: int) -> list[dict]:
    alerts = []
    now = time.time()
    warn_idle_sec = max(60, idle_limit_sec // 2) if idle_limit_sec > 0 else 180
    for vid, info in (state.get("videos") or {}).items():
        status = info.get("status")
        rnd = info.get("round", 0)
        if status == "TIMEOUT" or info.get("timed_out"):
            alerts.append({
                "vid": vid,
                "round": rnd,
                "status": status,
                "timeout_kind": info.get("timeout_kind"),
                "elapsed_sec": info.get("elapsed_sec"),
                "idle_sec": info.get("idle_sec"),
                "error": info.get("error"),
            })
        elif status == "RUNNING":
            log_path = ASTRA_ROOT / vid / f"r{rnd}" / "logs" / "codex.log"
            if log_path.is_file():
                log_idle = round(max(0.0, now - log_path.stat().st_mtime), 1)
                if log_idle >= warn_idle_sec:
                    alerts.append({
                        "vid": vid,
                        "round": rnd,
                        "status": "RUNNING_IDLE_WARNING",
                        "log_idle_sec": log_idle,
                        "idle_limit_sec": idle_limit_sec,
                    })
    return alerts


def run_text(cmd: list[str]) -> str:
    p = subprocess.run(cmd, capture_output=True, text=True)
    return (p.stdout or "").strip()


def summarize_verdict(vpath: Path) -> dict:
    if not vpath.is_file():
        return {"error": f"missing {vpath}"}
    d = json.loads(vpath.read_text(encoding="utf-8"))
    em = d.get("enforced_metrics") or {}
    failed = []
    for f in d.get("failed_questions") or []:
        failed.append({
            "qid": f.get("question_id"),
            "iid": f.get("instance_id"),
            "cats": f.get("fail_categories"),
            "reason": (f.get("reason") or "")[:160],
        })
    return {
        "gate_status": d.get("gate_status"),
        "verdict": d.get("verdict"),
        "round": d.get("round"),
        "audit_63": d.get("audit_63_pass"),
        "preflight": d.get("preflight_pass"),
        "difficulty": d.get("difficulty_pass"),
        "h264": d.get("codec_h264_pass"),
        "en_cap": d.get("english_captions_pass"),
        "silent": d.get("silent_qa_pass"),
        "hard": f"{em.get('hard_count')}/{em.get('total_questions')} ({em.get('hard_ratio')})",
        "raw_hard_ratio": em.get("raw_hard_ratio"),
        "easy": em.get("easy_count"),
        "true_easy": em.get("true_easy_count"),
        "shortcut": em.get("shortcut_count"),
        "silent_fail": em.get("silent_fail_count"),
        "surgical_r3_target_qids": d.get("surgical_r3_target_qids"),
        "overrides": em.get("overrides"),
        "summary": d.get("summary"),
        "failed": failed,
        "verdict_path": str(vpath),
        "report_path": str(vpath.with_name("astra_report.md")),
    }


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--dispatch", type=int, default=0, help="Max concurrency to dispatch")
    parser.add_argument("--vids", nargs="*", default=None, help="Explicit vids to dump diagnostics for")
    parser.add_argument("--mark-reported", nargs="*", default=None, help="Mark vids as reported")
    args = parser.parse_args()

    out = {
        "uptime": run_text(["uptime"]),
        "mem": run_text(["free", "-h"]).splitlines()[:2],
    }

    if args.dispatch > 0:
        disp_raw = run_text([PYTHON_BIN, str(QC_MANAGER), "dispatch", "--max-concurrency", str(args.dispatch)])
        try:
            out["dispatch"] = json.loads(disp_raw)
        except Exception:
            out["dispatch"] = disp_raw

    st_cmd = [PYTHON_BIN, str(QC_MANAGER), "status"]
    if args.mark_reported:
        st_cmd += ["--mark-reported"] + args.mark_reported
    st_raw = run_text(st_cmd)
    st = json.loads(st_raw)
    out["status"] = st

    state = json.loads(STATE_FILE.read_text(encoding="utf-8")) if STATE_FILE.exists() else {"videos": {}}
    cfg = json.loads(RUNTIME_CONFIG.read_text(encoding="utf-8")) if RUNTIME_CONFIG.is_file() else {"codex_profile": DEFAULT_PROFILE}
    total_to, idle_to = resolve_timeouts()
    out["codex_profile"] = cfg.get("codex_profile", DEFAULT_PROFILE)
    out["timeouts_sec"] = {"total": total_to, "idle": idle_to}
    out["quota_alerts"] = scan_quota_alerts(state)
    out["timeout_alerts"] = scan_timeout_alerts(state, idle_to)
    target_vids = args.vids if args.vids is not None else [u["vid"] for u in st.get("unreported_results", [])]
    diags = {}
    for v in target_vids:
        info = state.get("videos", {}).get(v, {})
        vp = Path(info.get("verdict_path") or (ASTRA_ROOT / v / "astra_verdict.json"))
        diags[v] = summarize_verdict(vp)
    out["diagnostics"] = diags
    print(json.dumps(out, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
