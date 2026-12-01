#!/usr/bin/env python3
"""Parallel batch pre-staging helper for pi 1.6.12 + VideoQA case delivery.

Accelerates the mechanical I/O, format-validation, language-input planning,
contact-sheet extraction, embedded subtitle decoding, and ffprobe/prefix checks
across multiple newly passed `results/*_results.zip` packages concurrently.

Safety & Integrity Guarantee:
- Runs the official `videoqa-case-delivery/scripts/deliver.py prepare` and
  `runtime/pi-1.6.12/scripts/{tapflow.py, visual_frames.py, caption_tracks.py}`
  unchanged — never bypasses SHA-256 bindings or format checks.
- NEVER writes `language-review.json`, `decisions.jsonl`, or any QC verdict;
  all visual/content/silent-QA decisions remain 100% genuine reviewer work.
"""
from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor, as_completed
import datetime
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import time
from typing import Any
import zipfile

PROJECT_ROOT = Path(os.environ.get("VQA_WORKFLOW_ROOT") or Path(__file__).resolve().parent.parent).resolve()
WORKFLOW_DIR = PROJECT_ROOT / "VideoQA_Validation_Workflow"
DELIVERY_DIR = PROJECT_ROOT / "videoqa-case-delivery"
DELIVER_PY = DELIVERY_DIR / "scripts" / "deliver.py"
PI_SCRIPTS_DIR = DELIVERY_DIR / "runtime" / "pi-1.6.12" / "scripts"
TAPFLOW_PY = PI_SCRIPTS_DIR / "tapflow.py"
VISUAL_FRAMES_PY = PI_SCRIPTS_DIR / "visual_frames.py"
CAPTION_TRACKS_PY = PI_SCRIPTS_DIR / "caption_tracks.py"

JOB_ID_RE = re.compile(r"(\d{8}_\d{6}_\d{6}_[0-9a-f]{8})")
PREFIX_CUTOFF_RE = re.compile(r"^prefix-([0-9]+(?:\.[0-9]+)?)\.mp4$")


def sha256_file(path: Path, chunk_size: int = 1024 * 1024) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        while True:
            buf = fh.read(chunk_size)
            if not buf:
                break
            h.update(buf)
    return h.hexdigest()


def inspect_result_zip(zip_path: Path) -> dict[str, Any]:
    """Read evaluation.json and records/plan.json from a results ZIP without extracting."""
    info: dict[str, Any] = {
        "result_zip": str(zip_path.resolve()),
        "name": zip_path.name,
        "mtime": zip_path.stat().st_mtime,
        "status": None,
        "passing_models": [],
        "video_id": None,
        "video_sha256": None,
        "job_id": None,
    }
    m = JOB_ID_RE.search(zip_path.name)
    if m:
        info["job_id"] = m.group(1)
    with zipfile.ZipFile(zip_path, "r") as zf:
        names = set(zf.namelist())
        if "evaluation.json" in names:
            ev = json.loads(zf.read("evaluation.json").decode("utf-8"))
            info["status"] = ev.get("status")
            info["passing_models"] = ev.get("passing_models") or []
            info["automatic_round_outcomes"] = ev.get("automatic_round_outcomes") or {}
        if "records/plan.json" in names:
            plan = json.loads(zf.read("records/plan.json").decode("utf-8"))
            info["video_id"] = plan.get("video_id")
            info["video_sha256"] = plan.get("video_sha256")
            info["plan_id"] = plan.get("plan_id")
    return info


def sha256_zip_member(zip_path: Path, member: str) -> str | None:
    try:
        with zipfile.ZipFile(zip_path, "r") as zf:
            if member not in zf.namelist():
                return None
            h = hashlib.sha256()
            with zf.open(member, "r") as fh:
                while True:
                    buf = fh.read(1024 * 1024)
                    if not buf:
                        break
                    h.update(buf)
            return h.hexdigest()
    except Exception:
        return None


def resolve_fast_source(
    meta: dict[str, Any],
    jobs_dir: Path,
    fallback_sources: Path | None,
) -> tuple[Path | None, Path | None]:
    """Return (inner_zip, sources_dir) to avoid scanning multi-GB inbox directories.

    Prefers the exact matching job's `received/validation_case/*_VideoQA.zip` (after
    verifying its `video.mp4` SHA-256 matches `records/plan.json`), which also avoids
    requiring Node.js for re-exporting. Falls back to `run/source/` or `--sources`.
    """
    job_id = meta.get("job_id")
    expected_sha = meta.get("video_sha256")
    if job_id and jobs_dir.is_dir():
        job_dir = jobs_dir / job_id
        # 1) Best fast path: exact verified inner *_VideoQA.zip (no node export needed)
        case_dir = job_dir / "received" / "validation_case"
        if case_dir.is_dir():
            zips = sorted(case_dir.glob("*_VideoQA.zip"))
            for zpath in zips:
                if not expected_sha or sha256_zip_member(zpath, "video.mp4") == expected_sha:
                    return zpath, None
        # 2) Fallback: single-video run/source directory
        run_source = job_dir / "run" / "source"
        if (run_source / "video.mp4").is_file():
            if not expected_sha or sha256_file(run_source / "video.mp4") == expected_sha:
                return None, run_source
    return None, fallback_sources


def ffprobe_media(video_path: Path) -> dict[str, Any]:
    """Run ffprobe to capture stream geometry, duration, codecs, audio, and subtitle tracks."""
    cmd = [
        "ffprobe",
        "-v", "error",
        "-show_entries",
        "format=duration,start_time,size,bit_rate:stream=index,codec_type,codec_name,width,height,r_frame_rate,avg_frame_rate,start_time:stream_tags=language,title",
        "-of", "json",
        str(video_path),
    ]
    proc = subprocess.run(cmd, check=True, capture_output=True, text=True)
    data = json.loads(proc.stdout)
    fmt = data.get("format") or {}
    streams = data.get("streams") or []
    vstreams = [s for s in streams if s.get("codec_type") == "video"]
    astreams = [s for s in streams if s.get("codec_type") == "audio"]
    sstreams = [s for s in streams if s.get("codec_type") == "subtitle"]
    v0 = vstreams[0] if vstreams else {}
    return {
        "path": str(video_path),
        "duration_sec": float(fmt.get("duration") or 0.0),
        "start_time_sec": float(fmt.get("start_time") or 0.0),
        "size_bytes": int(fmt.get("size") or video_path.stat().st_size),
        "width": v0.get("width"),
        "height": v0.get("height"),
        "video_codec": v0.get("codec_name"),
        "r_frame_rate": v0.get("r_frame_rate"),
        "audio_streams": len(astreams),
        "subtitle_streams": [
            {
                "index": s.get("index"),
                "codec": s.get("codec_name"),
                "language": (s.get("tags") or {}).get("language"),
                "title": (s.get("tags") or {}).get("title"),
            }
            for s in sstreams
        ],
    }


def check_job_prefixes(job_dir: Path | None) -> list[dict[str, Any]]:
    """Verify derived prefix MP4s (if present in job_dir/run/media) via ffprobe duration."""
    if not job_dir:
        return []
    media_dir = job_dir / "run" / "media"
    if not media_dir.is_dir():
        return []
    checks: list[dict[str, Any]] = []
    for mp4 in sorted(media_dir.glob("prefix-*.mp4")):
        m = PREFIX_CUTOFF_RE.match(mp4.name)
        cutoff = float(m.group(1)) if m else None
        try:
            res = subprocess.run(
                [
                    "ffprobe",
                    "-v", "error",
                    "-show_entries", "format=duration,start_time",
                    "-of", "json",
                    str(mp4),
                ],
                check=True,
                capture_output=True,
                text=True,
            )
            fmt = json.loads(res.stdout).get("format") or {}
            dur = float(fmt.get("duration") or 0.0)
            start = float(fmt.get("start_time") or 0.0)
            within_cutoff = (cutoff is None) or (dur <= cutoff + 0.05 and start >= -0.01)
            checks.append({
                "file": mp4.name,
                "cutoff_sec": cutoff,
                "duration_sec": round(dur, 3),
                "start_time_sec": round(start, 4),
                "bytes": mp4.stat().st_size,
                "within_cutoff": within_cutoff,
            })
        except Exception as exc:
            checks.append({"file": mp4.name, "cutoff_sec": cutoff, "error": str(exc), "within_cutoff": False})
    return checks


def select_window_indices(total_windows: int, max_sheets: int | None) -> list[int]:
    """Select evenly spaced window indices (respecting pi's 10-sheet / 40-image read budget)."""
    if total_windows <= 0:
        return []
    if max_sheets is None or max_sheets >= total_windows:
        return list(range(total_windows))
    if max_sheets <= 0:
        return []
    if max_sheets == 1:
        return [0]
    return sorted({round(i * (total_windows - 1) / (max_sheets - 1)) for i in range(max_sheets)})


def render_sheet_window(
    python_bin: str,
    video_path: Path,
    win_idx: int,
    window: dict[str, Any],
    sheets_root: Path,
    ffmpeg_threads: int | None,
) -> dict[str, Any]:
    """Invoke pi 1.6.12 visual_frames.py --sheet for one language-input window."""
    out_dir = sheets_root / f"win_{win_idx:02d}"
    times_arg = ",".join(str(t) for t in window["sample_times"])
    env = os.environ.copy()
    if ffmpeg_threads and ffmpeg_threads >= 1:
        env["VQA_FFMPEG_THREADS"] = str(ffmpeg_threads)
    cmd = [
        python_bin,
        "-B",
        str(VISUAL_FRAMES_PY),
        str(video_path),
        "--times",
        times_arg,
        "--sheet",
        "--out-dir",
        str(out_dir),
    ]
    proc = subprocess.run(cmd, capture_output=True, text=True, env=env)
    if proc.returncode != 0:
        return {
            "window_index": win_idx,
            "start_sec": window["start_sec"],
            "end_sec": window["end_sec"],
            "ok": False,
            "error": (proc.stderr or proc.stdout).strip()[-500:],
        }
    payload = json.loads(proc.stdout)
    return {
        "window_index": win_idx,
        "start_sec": window["start_sec"],
        "end_sec": window["end_sec"],
        "sample_times": window["sample_times"],
        "ok": True,
        "sheet": payload.get("sheet"),
        "frame_count": len(payload.get("frames") or []),
    }


def prepare_one_package(
    meta: dict[str, Any],
    *,
    out_root: Path,
    jobs_dir: Path,
    fallback_sources: Path | None,
    python_bin: str,
    max_sheets: int | None,
    sheet_workers: int,
    ffmpeg_threads: int | None,
    skip_existing: bool,
) -> dict[str, Any]:
    t0 = time.monotonic()
    result_zip = Path(meta["result_zip"])
    slug_base = meta.get("video_id") or result_zip.stem
    job_suffix = (meta.get("job_id") or hashlib.sha256(result_zip.name.encode()).hexdigest()[:12])[-15:]
    safe_slug = re.sub(r"[^A-Za-z0-9._-]+", "_", f"{slug_base}__{job_suffix}")
    run_dir = out_root / safe_slug
    summary_path = run_dir / "prep_summary.json"

    if skip_existing and summary_path.is_file():
        existing = json.loads(summary_path.read_text(encoding="utf-8"))
        if existing.get("ok"):
            existing["skipped_existing"] = True
            return existing

    record: dict[str, Any] = {
        "ok": False,
        "result_zip": str(result_zip),
        "video_id": meta.get("video_id"),
        "job_id": meta.get("job_id"),
        "eval_status": meta.get("status"),
        "passing_models": meta.get("passing_models"),
        "run_dir": str(run_dir),
        "work_dir": str(run_dir / "work"),
        "reports_dir": str(run_dir / "reports"),
        "final_zip": str(run_dir / "final.zip"),
        "skipped_existing": False,
    }

    if run_dir.exists():
        # pi requires a fresh run directory; never overwrite silently unless empty
        if any(run_dir.iterdir()):
            record["error"] = f"Target run_dir already exists and is non-empty: {run_dir} (use --skip-existing or a new --out-dir)"
            record["elapsed_sec"] = round(time.monotonic() - t0, 2)
            return record
        run_dir.rmdir()

    inner_zip, fast_sources = resolve_fast_source(meta, jobs_dir, fallback_sources)
    if inner_zip is None and fast_sources is None:
        record["error"] = "No matching source video found in jobs/ or --sources"
        record["elapsed_sec"] = round(time.monotonic() - t0, 2)
        return record

    # 1) deliver.py prepare (validates ZIP, materializes final.zip, runs tapflow.py prepare)
    prep_cmd = [python_bin, "-B", str(DELIVER_PY), "prepare", str(result_zip), str(run_dir)]
    if inner_zip is not None:
        prep_cmd.extend(["--inner", str(inner_zip)])
    elif fast_sources is not None:
        prep_cmd.extend(["--sources", str(fast_sources)])

    prep_proc = subprocess.run(prep_cmd, cwd=str(DELIVERY_DIR), capture_output=True, text=True)
    if prep_proc.returncode != 0:
        record["stage_failed"] = "deliver.prepare"
        record["error"] = (prep_proc.stderr or prep_proc.stdout).strip()[-1000:]
        record["elapsed_sec"] = round(time.monotonic() - t0, 2)
        return record

    try:
        prepare_output = json.loads(prep_proc.stdout.strip().splitlines()[-1])
    except Exception:
        prepare_output = {"raw": prep_proc.stdout.strip()[-500:]}
    record["prepare_output"] = prepare_output

    if prepare_output.get("formatCheck") != "passed":
        record["stage_failed"] = "format_check"
        record["error"] = f"Format check did not pass: {prepare_output}"
        record["elapsed_sec"] = round(time.monotonic() - t0, 2)
        summary_path.write_text(json.dumps(record, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        return record

    # 2) tapflow.py language-input
    li_cmd = [
        python_bin,
        "-B",
        str(TAPFLOW_PY),
        "language-input",
        "--work",
        str(run_dir / "work"),
        "--reports",
        str(run_dir / "reports"),
    ]
    li_proc = subprocess.run(li_cmd, cwd=str(DELIVERY_DIR), capture_output=True, text=True)
    if li_proc.returncode != 0:
        record["stage_failed"] = "language_input"
        record["error"] = (li_proc.stderr or li_proc.stdout).strip()[-1000:]
        record["elapsed_sec"] = round(time.monotonic() - t0, 2)
        return record

    lang_plan = json.loads(li_proc.stdout)
    lang_plan_path = run_dir / "work" / "language-input.json"
    lang_plan_path.write_text(json.dumps(lang_plan, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    record["language_input_path"] = str(lang_plan_path)
    video_path = Path(lang_plan["video"])

    # 3) Decode any embedded subtitle tracks via caption_tracks.py (genuine pi cache)
    decoded_tracks: list[dict[str, Any]] = []
    for track in lang_plan.get("subtitle_tracks") or []:
        tidx = track.get("track_index")
        if not isinstance(tidx, int):
            continue
        ct_proc = subprocess.run(
            [
                python_bin,
                "-B",
                str(CAPTION_TRACKS_PY),
                "--work",
                str(run_dir / "work"),
                "--track",
                str(tidx),
                "--limit",
                "12",
            ],
            cwd=str(DELIVERY_DIR),
            capture_output=True,
            text=True,
        )
        if ct_proc.returncode == 0:
            ct_data = json.loads(ct_proc.stdout)
            decoded_tracks.append({
                "track_index": tidx,
                "status": ct_data.get("status"),
                "total_cues": ct_data.get("total_cues", 0),
                "sample_cues": (ct_data.get("cues") or [])[:3],
            })
        else:
            decoded_tracks.append({
                "track_index": tidx,
                "status": "error",
                "error": (ct_proc.stderr or ct_proc.stdout).strip()[-300:],
            })
    record["caption_tracks"] = decoded_tracks

    # 4) Parallel visual_frames.py --sheet contact-sheet generation for language review
    windows = lang_plan.get("windows") or []
    chosen = select_window_indices(len(windows), max_sheets)
    sheets_root = run_dir / "work" / "lang_sheets"
    sheet_results: list[dict[str, Any]] = []
    if chosen:
        with ThreadPoolExecutor(max_workers=max(1, sheet_workers)) as pool:
            futs = [
                pool.submit(
                    render_sheet_window,
                    python_bin,
                    video_path,
                    idx,
                    windows[idx],
                    sheets_root,
                    ffmpeg_threads,
                )
                for idx in chosen
            ]
            for fut in as_completed(futs):
                sheet_results.append(fut.result())
        sheet_results.sort(key=lambda r: r["window_index"])
    record["sheets"] = sheet_results
    record["sheets_ok"] = sum(1 for s in sheet_results if s.get("ok"))

    # 5) ffprobe media summary + derived prefix boundary verification
    try:
        record["ffprobe"] = ffprobe_media(video_path)
    except Exception as exc:
        record["ffprobe_error"] = str(exc)

    job_dir = (jobs_dir / meta["job_id"]) if meta.get("job_id") else None
    prefix_checks = check_job_prefixes(job_dir)
    record["prefix_checks"] = prefix_checks
    record["all_prefixes_within_cutoff"] = all(c.get("within_cutoff", False) for c in prefix_checks)

    record["ok"] = all(s.get("ok") for s in sheet_results)
    record["elapsed_sec"] = round(time.monotonic() - t0, 2)
    record["next_steps"] = [
        f"Inspect generated contact sheets in {sheets_root} (and decoded caption tracks if present).",
        f"Write genuine language-review.json into {run_dir / 'work' / 'language-review.json'} and run tapflow.py language.",
        f"Perform genuine silent-QA verification per item, write {run_dir / 'work' / 'decisions.jsonl'}, then run tapflow.py finalize & deliver.py pack.",
    ]
    summary_path.write_text(json.dumps(record, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return record


def parse_since(raw: str | None) -> float | None:
    if not raw:
        return None
    s = raw.strip()
    if re.fullmatch(r"\d{2}:\d{2}(?::\d{2})?", s):
        today = datetime.date.today().isoformat()
        fmt = "%Y-%m-%d %H:%M:%S" if len(s) == 8 else "%Y-%m-%d %H:%M"
        return datetime.datetime.strptime(f"{today} {s}", fmt).timestamp()
    return datetime.datetime.fromisoformat(s).timestamp()


def discover_results(
    explicit: list[Path],
    results_dir: Path,
    *,
    since_ts: float | None,
    only_pass: bool,
    limit: int | None,
) -> list[dict[str, Any]]:
    candidates = [p.resolve() for p in explicit] if explicit else sorted(
        results_dir.glob("*_results.zip"), key=lambda p: p.stat().st_mtime, reverse=True
    )
    selected: list[dict[str, Any]] = []
    for path in candidates:
        if not path.is_file():
            continue
        if since_ts is not None and path.stat().st_mtime < since_ts:
            continue
        try:
            meta = inspect_result_zip(path)
        except Exception:
            continue
        if only_pass and meta.get("status") != "pass":
            continue
        selected.append(meta)
        if limit is not None and len(selected) >= limit:
            break
    return selected


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "results",
        nargs="*",
        type=Path,
        help="Explicit *_results.zip paths; if omitted, scans --results-dir.",
    )
    parser.add_argument(
        "--results-dir",
        type=Path,
        default=WORKFLOW_DIR / "results",
        help="Directory to scan for *_results.zip when no explicit paths are given.",
    )
    parser.add_argument(
        "--jobs-dir",
        type=Path,
        default=WORKFLOW_DIR / "jobs",
        help="Workflow jobs directory for fast SHA-256-verified source lookup.",
    )
    parser.add_argument(
        "--sources",
        type=Path,
        default=WORKFLOW_DIR / "inbox",
        help="Fallback sources directory if matching job directory is unavailable.",
    )
    parser.add_argument(
        "--out-dir",
        type=Path,
        default=PROJECT_ROOT / "pi_batch_stage",
        help="Output root directory holding per-package pre-staged pi runs.",
    )
    parser.add_argument(
        "--since",
        help="Only include result ZIPs modified at/after HH:MM or ISO timestamp (server local time).",
    )
    parser.add_argument(
        "--all-statuses",
        action="store_true",
        help="Include both pass and fail result ZIPs (default: only status==pass).",
    )
    parser.add_argument("--limit", type=int, help="Max number of packages to pre-stage.")
    parser.add_argument(
        "--workers",
        type=int,
        default=4,
        help="Concurrent packages to pre-stage in parallel (default: 4).",
    )
    parser.add_argument(
        "--sheet-workers",
        type=int,
        default=2,
        help="Concurrent visual_frames.py --sheet calls per package (default: 2).",
    )
    parser.add_argument(
        "--sheets",
        default="4",
        help="Number of evenly-spaced 2x2 language contact sheets to pre-render per package, or 'all' (default: 4).",
    )
    parser.add_argument(
        "--ffmpeg-threads",
        type=int,
        default=2,
        help="Optional VQA_FFMPEG_THREADS hint for visual_frames calls (default: 2).",
    )
    parser.add_argument(
        "--skip-existing",
        action="store_true",
        help="Skip packages that already have a successful prep_summary.json in --out-dir.",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Discover matching packages and print plan without creating files.",
    )
    args = parser.parse_args()

    max_sheets: int | None
    if str(args.sheets).strip().lower() == "all":
        max_sheets = None
    else:
        max_sheets = max(0, int(args.sheets))

    since_ts = parse_since(args.since)
    packages = discover_results(
        args.results,
        args.results_dir,
        since_ts=since_ts,
        only_pass=not args.all_statuses,
        limit=args.limit,
    )

    if args.dry_run:
        print(json.dumps({
            "dry_run": True,
            "matched_count": len(packages),
            "workers": args.workers,
            "sheet_workers": args.sheet_workers,
            "sheets_per_pkg": args.sheets,
            "packages": [
                {
                    "name": p["name"],
                    "video_id": p.get("video_id"),
                    "job_id": p.get("job_id"),
                    "status": p.get("status"),
                    "passing_models": p.get("passing_models"),
                }
                for p in packages
            ],
        }, ensure_ascii=False, indent=2))
        return 0

    if not packages:
        print(json.dumps({"ok": True, "matched_count": 0, "results": []}, ensure_ascii=False, indent=2))
        return 0

    args.out_dir.mkdir(parents=True, exist_ok=True)
    t_batch = time.monotonic()
    python_bin = sys.executable

    results: list[dict[str, Any]] = []
    with ThreadPoolExecutor(max_workers=max(1, args.workers)) as pool:
        future_map = {
            pool.submit(
                prepare_one_package,
                meta,
                out_root=args.out_dir.resolve(),
                jobs_dir=args.jobs_dir.resolve(),
                fallback_sources=args.sources.resolve() if args.sources else None,
                python_bin=python_bin,
                max_sheets=max_sheets,
                sheet_workers=args.sheet_workers,
                ffmpeg_threads=args.ffmpeg_threads,
                skip_existing=args.skip_existing,
            ): meta
            for meta in packages
        }
        for fut in as_completed(future_map):
            res = fut.result()
            results.append(res)
            status_tag = "OK" if res.get("ok") else "ERR"
            print(
                f"[{status_tag}] {res.get('video_id') or Path(res['result_zip']).name} "
                f"({res.get('elapsed_sec', 0)}s, sheets={res.get('sheets_ok', 0)}, "
                f"prefixes={len(res.get('prefix_checks') or [])})",
                file=sys.stderr,
                flush=True,
            )

    results.sort(key=lambda r: r.get("result_zip", ""))
    manifest = {
        "generated_at": datetime.datetime.now().isoformat(timespec="seconds"),
        "out_dir": str(args.out_dir.resolve()),
        "workers": args.workers,
        "sheet_workers": args.sheet_workers,
        "sheets_per_pkg": args.sheets,
        "total": len(results),
        "succeeded": sum(1 for r in results if r.get("ok")),
        "failed": sum(1 for r in results if not r.get("ok")),
        "elapsed_sec": round(time.monotonic() - t_batch, 2),
        "packages": results,
    }
    manifest_path = args.out_dir / "batch_prep_manifest.json"
    manifest_path.write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(manifest, ensure_ascii=False, indent=2))
    return 0 if manifest["failed"] == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
