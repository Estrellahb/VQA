#!/usr/bin/env python3
"""Unified CLI for the Plan C+ VideoQA Hard Sourcing & Deduplication Pipeline."""

from __future__ import annotations

import argparse
import csv
import json
import sys
from pathlib import Path
from typing import Any

from sourcing.bridge import bridge_to_authoring
from sourcing.local_prep import local_prepare_batch
from sourcing.config import (
    detect_mihomo_proxy,
    get_db_path,
    get_download_dir,
    load_dotenv_local,
    load_playbooks,
    load_quotas,
)
from sourcing.db import SourcingDB
from sourcing.downloader import download_approved
from sourcing.prefilter import prefilter_downloaded
from sourcing.screening import score_metadata, screen_and_approve
from sourcing.sources.archive_org import discover_archive_org
from sourcing.sources.nasa_svs import discover_nasa
from sourcing.sources.pbs import discover_pbs
from sourcing.sources.peertube import discover_peertube
from sourcing.sources.vimeo_cc import discover_vimeo_cc
from sourcing.sources.youtube import discover_youtube_api, discover_youtube_ytdlp


def _resolve_queries(category: str, subcategory: str, explicit_query: str | None) -> list[str]:
    if explicit_query:
        return [explicit_query]
    pb = load_playbooks()
    cat_map = pb.get(category) or {}
    if subcategory and subcategory in cat_map:
        return list(cat_map[subcategory])
    if cat_map:
        out = []
        for qs in cat_map.values():
            if qs:
                out.append(qs[0])
        return out[:5]
    return [f"{category} {subcategory} step by step full process".strip()]


def cmd_init_db(args: argparse.Namespace) -> int:
    db = SourcingDB(get_db_path(args.db))
    print(f"Initialized SQLite registry at: {db.db_path}")
    db.close()
    return 0


def cmd_import_existing(args: argparse.Namespace) -> int:
    csv_path = Path(args.csv_path)
    if not csv_path.is_file():
        print(f"ERROR: CSV file not found: {csv_path}", file=sys.stderr)
        return 2
    db = SourcingDB(get_db_path(args.db))
    res = db.import_master_registry_csv(csv_path)
    print(f"Imported {res['rows_read']} rows -> added {res['fingerprints_added']} dedup fingerprints into {db.db_path}")
    db.close()
    return 0


def cmd_discover(args: argparse.Namespace) -> int:
    db = SourcingDB(get_db_path(args.db))
    proxy_url = None if args.no_proxy else detect_mihomo_proxy(args.proxy)
    queries = _resolve_queries(args.category, args.subcategory, args.query)

    sources = (
        ["youtube", "peertube", "pbs", "nasa", "vimeo", "archive"]
        if args.source == "all"
        else [args.source]
    )

    total_ins, total_dup, total_pre_rej = 0, 0, 0

    for src in sources:
        for q in queries:
            print(f"[DISCOVER] source={src} | {args.category}/{args.subcategory or '*'} | query='{q}' | proxy={proxy_url or 'direct'}")
            try:
                if src == "youtube":
                    if args.ytdlp_fallback:
                        cands = discover_youtube_ytdlp(q, args.category, args.subcategory, limit=args.limit, proxy_url=proxy_url)
                    else:
                        cands = discover_youtube_api(
                            q, args.category, args.subcategory, limit=args.limit,
                            proxy_url=proxy_url, published_after=args.published_after,
                            creative_commons_only=args.cc_only,
                        )
                elif src == "peertube":
                    cands = discover_peertube(
                        q, args.category, args.subcategory, limit=args.limit,
                        proxy_url=proxy_url, require_captions=args.require_captions,
                    )
                elif src == "pbs":
                    cands = discover_pbs(
                        q, args.category, args.subcategory, limit=args.limit,
                        proxy_url=proxy_url, seed_url=args.seed_url,
                    )
                elif src == "nasa":
                    cands = discover_nasa(q, args.category, args.subcategory, limit=args.limit, proxy_url=proxy_url)
                elif src == "vimeo":
                    cands = discover_vimeo_cc(
                        q, args.category, args.subcategory, limit=args.limit,
                        proxy_url=proxy_url, seed_url=args.seed_url,
                    )
                elif src == "archive":
                    cands = discover_archive_org(q, args.category, args.subcategory, limit=args.limit, proxy_url=proxy_url)
                else:
                    raise ValueError(f"Unsupported source: {src}")
            except Exception as exc:
                print(f"  [ERROR] {src} failed: {exc}", file=sys.stderr)
                continue

            ins, dup, pre_rej = 0, 0, 0
            for c in cands:
                # Quick metadata pre-score (hard title redlines still recorded or filtered)
                m = score_metadata(c)
                c["screen_score"] = m["score"]
                c["warnings"] = m["warnings"]
                if not m["pass"]:
                    c["status"] = "sub_rejected"
                    pre_rej += 1
                ok, cid, reason = db.register_candidate(c)
                if ok:
                    if not m["pass"] and cid is not None:
                        db.update_candidate(cid, {"reject_reason": "; ".join(m["rejects"])})
                    ins += 1
                else:
                    dup += 1

            total_ins += ins
            total_dup += dup
            total_pre_rej += pre_rej
            db.log_run(
                stage="discover",
                source=src,
                category_en=args.category,
                subcategory_en=args.subcategory,
                query=q,
                inserted=ins,
                dup_skipped=dup,
                rejected=pre_rej,
            )
            print(f"  -> fetched={len(cands)} | inserted={ins} | dedup_skipped={dup} | title_redline_rejected={pre_rej}")

    print(f"\nDiscover complete: inserted={total_ins}, dedup_skipped={total_dup}, title_redline_rejected={total_pre_rej}")
    db.close()
    return 0


def cmd_screen_subs(args: argparse.Namespace) -> int:
    db = SourcingDB(get_db_path(args.db))
    proxy_url = None if args.no_proxy else detect_mihomo_proxy(args.proxy)
    res = screen_and_approve(
        db=db,
        platform=args.source,
        category_en=args.category or None,
        subcategory_en=args.subcategory or None,
        top_percent=args.top_percent,
        min_approve=args.min_approve,
        proxy_url=proxy_url,
        limit=args.limit,
    )
    print(json.dumps(res, ensure_ascii=False, indent=2))
    db.close()
    return 0


def cmd_download(args: argparse.Namespace) -> int:
    db = SourcingDB(get_db_path(args.db))
    mode = "direct" if args.no_proxy else args.proxy_mode
    res = download_approved(
        db=db,
        platform=args.source,
        category_en=args.category or None,
        subcategory_en=args.subcategory or None,
        limit=args.limit,
        download_dir=get_download_dir(args.download_dir),
        proxy="" if args.no_proxy else args.proxy,
        proxy_file=args.proxy_file,
        proxy_mode=mode,
        cookies_file=args.cookies,
        rate_limit=args.rate_limit,
        sleep_min=args.sleep_min,
        sleep_max=args.sleep_max,
        dry_run=args.dry_run,
    )
    print(json.dumps(res, ensure_ascii=False, indent=2))
    db.close()
    return 0


def cmd_prefilter(args: argparse.Namespace) -> int:
    db = SourcingDB(get_db_path(args.db))
    counts = prefilter_downloaded(
        db=db,
        visual_check=args.visual_check,
        require_en_sub=args.require_en_sub,
        limit=args.limit,
    )
    print(json.dumps(counts, ensure_ascii=False, indent=2))
    db.close()
    return 0


def cmd_status(args: argparse.Namespace) -> int:
    db = SourcingDB(get_db_path(args.db))
    stats = db.summary_stats()
    quotas = load_quotas()
    proxy = detect_mihomo_proxy()

    print(f"DB Path      : {db.db_path}")
    print(f"Active Proxy : {proxy or 'None (direct)'}")
    print(f"Candidates   : {stats['total_candidates']} | External History Fingerprints: {stats['external_history_fingerprints']}")
    print(f"By Status    : {stats['by_status']}")
    print(f"By Platform  : {stats['by_platform']}")
    print("\nCategory Quota Progress:")
    cat_map = {r["category_en"]: r for r in stats["by_category"]}
    for c in quotas["categories"]:
        ce = c["category_en"]
        row = cat_map.get(ce, {"total": 0, "approved_plus": 0, "prefilter_pass": 0})
        print(
            f"  {c['category_zh']:6s} ({ce:18s}) | Quota={c['quota']:3d} | "
            f"Discovered={row['total']:4d} | Approved+={row['approved_plus']:3d} | PrefilterPass={row['prefilter_pass']:3d}"
        )
    db.close()
    return 0


def cmd_export_queue(args: argparse.Namespace) -> int:
    db = SourcingDB(get_db_path(args.db))
    statuses = [s.strip() for s in args.statuses.split(",") if s.strip()]
    rows = db.fetch_candidates(
        statuses=statuses,
        platform=args.source,
        category_en=args.category or None,
        limit=args.limit,
    )
    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    if out.suffix.lower() == ".csv":
        fields = [
            "id", "platform", "source_id", "category_en", "subcategory_en", "title",
            "duration_sec", "width", "height", "codec", "wpm", "screen_score",
            "status", "canonical_url", "local_video_path", "local_sub_path", "file_sha256",
        ]
        with out.open("w", encoding="utf-8-sig", newline="") as f:
            w = csv.DictWriter(f, fieldnames=fields)
            w.writeheader()
            for r in rows:
                w.writerow({k: r.get(k, "") for k in fields})
    else:
        out.write_text(json.dumps(rows, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"Exported {len(rows)} candidates ({statuses}) to {out}")
    db.close()
    return 0


def cmd_bridge_to_authoring(args: argparse.Namespace) -> int:
    db = SourcingDB(get_db_path(args.db))
    statuses = [s.strip() for s in args.statuses.split(",") if s.strip()]
    res = bridge_to_authoring(
        db=db,
        batch_name=args.batch_name,
        work_videos_root=Path(args.work_videos_dir) if args.work_videos_dir else None,
        statuses=statuses,
        limit=args.limit,
        transcode_h264=not args.no_transcode,
    )
    print(json.dumps(res, ensure_ascii=False, indent=2))
    db.close()
    return 0


def cmd_local_prepare(args: argparse.Namespace) -> int:
    db = SourcingDB(get_db_path(args.db))
    staging = Path(args.staging_dir) if args.staging_dir else (get_download_dir().parent / "staged_batches")
    statuses = [s.strip() for s in args.statuses.split(",") if s.strip()]
    res = local_prepare_batch(
        db=db,
        batch_name=args.batch_name,
        staging_root=staging,
        statuses=statuses,
        limit=args.limit,
        whisper_model=args.whisper_model,
        min_asr_words=args.min_asr_words,
        allow_borderline=args.allow_borderline,
    )
    print(json.dumps(res, ensure_ascii=False, indent=2))
    db.close()
    return 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="Plan C+ VideoQA Multi-Source Sourcing & Dedup Pipeline")
    p.add_argument("--db", help="Override SQLite DB path")
    sub = p.add_subparsers(dest="command", required=True)

    sp = sub.add_parser("init-db", help="Initialize SQLite 4-layer deduplication DB")
    sp.set_defaults(func=cmd_init_db)

    sp = sub.add_parser("import-existing", help="Import existing vqa_master_registry.csv to block duplicates/rejects")
    sp.add_argument("csv_path", help="Path to existing master registry CSV")
    sp.set_defaults(func=cmd_import_existing)

    sp = sub.add_parser("discover", help="Discover candidate metadata from sources 1-5 (zero video download)")
    sp.add_argument("--source", required=True, choices=["youtube", "peertube", "pbs", "nasa", "vimeo", "archive", "all"])
    sp.add_argument("--category", required=True, help="Official English category (e.g. 'Daily Life', 'Tech & Science')")
    sp.add_argument("--subcategory", default="", help="Official English subcategory (e.g. 'DIY & Crafts')")
    sp.add_argument("--query", help="Override default playbook search query")
    sp.add_argument("--seed-url", help="Optional playlist/channel/show URL for PBS or Vimeo")
    sp.add_argument("--limit", type=int, default=30)
    sp.add_argument("--published-after", help="ISO date for YouTube freshness (e.g. 2025-01-01T00:00:00Z)")
    sp.add_argument("--cc-only", action="store_true", help="YouTube Creative Commons filter")
    sp.add_argument("--require-captions", action="store_true", help="PeerTube strict hasCaptions=true filter")
    sp.add_argument("--ytdlp-fallback", action="store_true", help="Use yt-dlp search if YOUTUBE_API_KEY is unset")
    sp.add_argument("--proxy", help="Explicit proxy URL (defaults to auto-detected Mihomo)")
    sp.add_argument("--no-proxy", action="store_true", help="Disable proxy")
    sp.set_defaults(func=cmd_discover)

    sp = sub.add_parser("screen-subs", help="Screen transcripts (youtube-transcript-api) & approve top N%")
    sp.add_argument("--source", default="all", choices=["youtube", "peertube", "pbs", "nasa_svs", "vimeo_cc", "archive_org", "all"])
    sp.add_argument("--category", default="")
    sp.add_argument("--subcategory", default="")
    sp.add_argument("--top-percent", type=float, default=10.0, help="Approve only top N%% highest-scoring candidates")
    sp.add_argument("--min-approve", type=int, default=1)
    sp.add_argument("--limit", type=int, default=200)
    sp.add_argument("--proxy", help="Explicit proxy URL (defaults to auto-detected Mihomo)")
    sp.add_argument("--proxy-mode", default="auto", choices=["auto", "direct", "always"], help="auto: direct first, fallback to Mihomo on rate-limit/403/bot (default)")
    sp.add_argument("--no-proxy", action="store_true")
    sp.set_defaults(func=cmd_screen_subs)

    sp = sub.add_parser("download", help="Download approved candidates via residential/Mihomo proxy & rate limits")
    sp.add_argument("--source", default="all", choices=["youtube", "peertube", "pbs", "nasa_svs", "vimeo_cc", "archive_org", "all"])
    sp.add_argument("--category", default="")
    sp.add_argument("--subcategory", default="")
    sp.add_argument("--limit", type=int, default=10)
    sp.add_argument("--download-dir", help="Override download directory")
    sp.add_argument("--proxy", help="Explicit proxy URL (defaults to auto-detected Mihomo)")
    sp.add_argument("--proxy-mode", default="auto", choices=["auto", "direct", "always"], help="auto: direct first, fallback to Mihomo on rate-limit/403/bot (default)")
    sp.add_argument("--no-proxy", action="store_true")
    sp.add_argument("--proxy-file", help="Newline-delimited proxy pool file for rotation")
    sp.add_argument("--cookies", help="Optional Netscape cookies.txt for yt-dlp")
    sp.add_argument("--rate-limit", default=None, help="yt-dlp limit-rate (default 2M)")
    sp.add_argument("--sleep-min", type=float, default=None)
    sp.add_argument("--sleep-max", type=float, default=None)
    sp.add_argument("--dry-run", action="store_true", help="Print commands without downloading")
    sp.set_defaults(func=cmd_download)

    sp = sub.add_parser("prefilter", help="Run offline ffprobe/ffmpeg hard pre-filter on downloaded files")
    sp.add_argument("--visual-check", action="store_true", help="Run ffmpeg freeze & scene-cut check")
    sp.add_argument("--require-en-sub", action="store_true", help="0-token strict gate: reject if neither embedded nor sidecar English subtitle exists")
    sp.add_argument("--limit", type=int, default=100)
    sp.set_defaults(func=cmd_prefilter)

    sp = sub.add_parser("status", help="Show DB counts, proxy status, and 8-category quota progress")
    sp.set_defaults(func=cmd_status)

    sp = sub.add_parser("export-queue", help="Export passed candidates to JSON or CSV for authoring")
    sp.add_argument("--out", required=True, help="Output .json or .csv path")
    sp.add_argument("--statuses", default="prefilter_pass", help="Comma-separated statuses to export")
    sp.add_argument("--source", default="all")
    sp.add_argument("--category", default="")
    sp.add_argument("--limit", type=int, default=500)
    sp.set_defaults(func=cmd_export_queue)

    sp = sub.add_parser("bridge-to-authoring", help="Standardize H.264, check catalog.sqlite, and deliver to <VQA_ROOT>/authoring/work_videos/")
    sp.add_argument("--batch-name", help="Batch directory name under work_videos (default: 自动采集_YYYYMMDD_N条)")
    sp.add_argument("--work-videos-dir", help="Override <VQA_ROOT>/authoring/work_videos")
    sp.add_argument("--statuses", default="prefilter_pass", help="Comma-separated statuses to bridge (e.g. prefilter_pass,prefilter_review)")
    sp.add_argument("--limit", type=int, default=10)
    sp.add_argument("--no-transcode", action="store_true", help="Copy original codec without H.264 standardization")
    sp.set_defaults(func=cmd_bridge_to_authoring)

    sp = sub.add_parser("local-prepare", help="Run full local RTX GPU pipeline: visual check -> Whisper ASR/mov_text mux -> prescreen_ssim.py")
    sp.add_argument("--batch-name", required=True, help="Output batch name for staging & delivery to authoring server")
    sp.add_argument("--staging-dir", help="Override local staging root")
    sp.add_argument("--statuses", default="downloaded")
    sp.add_argument("--limit", type=int, default=15)
    sp.add_argument("--whisper-model", default="small", help="faster-whisper model (small/medium/base)")
    sp.add_argument("--min-asr-words", type=int, default=35)
    sp.add_argument("--allow-borderline", action="store_true", help="Also accept SSIM borderline_review items")
    sp.set_defaults(func=cmd_local_prepare)

    return p


def main(argv: list[str] | None = None) -> int:
    load_dotenv_local()
    parser = build_parser()
    args = parser.parse_args(argv)
    return int(args.func(args))


if __name__ == "__main__":
    raise SystemExit(main())
