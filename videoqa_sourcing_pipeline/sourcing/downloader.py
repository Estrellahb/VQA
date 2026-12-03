"""Residential/Mihomo-proxied, rate-limited yt-dlp downloader with SHA-256 dedup writeback."""

from __future__ import annotations

import json
import os
import random
import re
import shutil
import subprocess
import sys
import time
import urllib.request
from pathlib import Path
from typing import Any

from sourcing.config import detect_mihomo_proxy, get_download_dir
from sourcing.db import SourcingDB


def _safe_slug(text: str, max_len: int = 48) -> str:
    s = re.sub(r"[^A-Za-z0-9\u4e00-\u9fff_-]+", "_", (text or "").strip())
    return s.strip("_")[:max_len] or "video"


def load_proxy_pool(proxy: str | None = None, proxy_file: str | None = None) -> list[str]:
    pool: list[str] = []
    pf = proxy_file or os.environ.get("YTDLP_PROXY_FILE", "").strip()
    if pf and Path(pf).is_file():
        for line in Path(pf).read_text(encoding="utf-8", errors="ignore").splitlines():
            p = line.strip()
            if p and not p.startswith("#"):
                pool.append(p)
    if not pool:
        detected = detect_mihomo_proxy(proxy)
        if detected:
            pool.append(detected)
    return pool


def _find_ytdlp() -> str | None:
    # Do NOT call .resolve() on sys.executable, which would dereference venv symlinks to /usr/bin/python3
    exe = "yt-dlp.exe" if os.name == "nt" else "yt-dlp"
    for d in (
        Path(sys.executable).parent,
        Path(sys.executable).parent / "Scripts",
        Path.home() / "AppData" / "Roaming" / "Python" / f"Python{sys.version_info.major}{sys.version_info.minor}" / "Scripts",
    ):
        cand = d / exe
        if cand.is_file():
            return str(cand)
    return shutil.which("yt-dlp")


def _find_js_runtime() -> str | None:
    """Detect node/deno runtime for yt-dlp YouTube nsig extraction."""
    for name, extra_paths in (
        ("node", ["/opt/node-v24.22.3-linux-x64/bin/node", "/usr/local/bin/node", "/usr/bin/node"]),
        ("deno", ["/root/.deno/bin/deno", "/usr/local/bin/deno"]),
    ):
        found = shutil.which(name)
        if found:
            return f"{name}:{found}"
        for ep in extra_paths:
            if Path(ep).is_file():
                return f"{name}:{ep}"
    return None


def _fmt_vtt_ts(sec: float) -> str:
    ms = int(round(max(0.0, sec) * 1000))
    h, rem = divmod(ms, 3600000)
    m, rem = divmod(rem, 60000)
    s, ms = divmod(rem, 1000)
    return f"{h:02d}:{m:02d}:{s:02d}.{ms:03d}"


def write_youtube_vtt_via_transcript_api(video_id: str, dest_vtt: Path, proxy_url: str | None = None) -> Path | None:
    """Fetch timed English subtitles via youtube-transcript-api and write standard WebVTT (avoids yt-dlp timedtext 429)."""
    try:
        from youtube_transcript_api import YouTubeTranscriptApi
    except ImportError:
        return None
    try:
        proxy_cfg = None
        if proxy_url:
            try:
                from youtube_transcript_api.proxies import GenericProxyConfig
                proxy_cfg = GenericProxyConfig(http_url=proxy_url, https_url=proxy_url)
            except Exception:
                proxy_cfg = None
        api = YouTubeTranscriptApi(proxy_config=proxy_cfg) if proxy_cfg else YouTubeTranscriptApi()
        tlist = api.list(video_id)
        try:
            tr = tlist.find_manually_created_transcript(["en", "en-US", "en-GB"])
        except Exception:
            tr = tlist.find_generated_transcript(["en", "en-US", "en-GB"])
        fetched = tr.fetch()
        lines = ["WEBVTT", ""]
        for sn in fetched:
            start = float(sn["start"] if isinstance(sn, dict) else getattr(sn, "start", 0.0))
            dur = float(sn["duration"] if isinstance(sn, dict) else getattr(sn, "duration", 2.0))
            txt = str(sn["text"] if isinstance(sn, dict) else getattr(sn, "text", "")).replace("\n", " ").strip()
            if txt:
                lines.append(f"{_fmt_vtt_ts(start)} --> {_fmt_vtt_ts(start + max(0.2, dur))}")
                lines.append(txt)
                lines.append("")
        dest_vtt.write_text("\n".join(lines), encoding="utf-8")
        return dest_vtt
    except Exception:
        return None


def build_ytdlp_command(
    ytdlp_bin: str,
    url: str,
    out_template: Path,
    archive_file: Path,
    proxy_url: str | None = None,
    cookies_file: str | None = None,
    rate_limit: str = "2M",
    sleep_min: float = 3.0,
    sleep_max: float = 8.0,
    max_filesize: str = "350M",
) -> list[str]:
    """Construct Plan C+ compliant yt-dlp CLI arguments (H.264 >=720p, <=350M, throttled)."""
    is_yt = "youtube.com" in url or "youtu.be" in url
    cmd = [
        ytdlp_bin,
        "--no-playlist",
        "--no-overwrites",
        "--socket-timeout", "25",
        "--max-filesize", max_filesize,
        "--match-filter", "duration >= 300 & duration <= 900 & !is_live",
        "-f", (
            "bestvideo[height=720][vcodec^=avc1][tbr<=3000]+bestaudio[ext=m4a]/"
            "bestvideo[height>=720][height<=1080][vcodec^=avc1][tbr<=3500]+bestaudio[ext=m4a]/"
            "bestvideo[height>=720][height<=1080][tbr<=3500]+bestaudio/"
            "best[height=720][ext=mp4]/best[height>=720][height<=1080][ext=mp4]/"
            "best[height>=720][height<=1080]/best[height>=720]"
        ),
        "--merge-output-format", "mp4",
        "--limit-rate", rate_limit,
        "--sleep-requests", "1.5",
        "--sleep-interval", str(sleep_min),
        "--max-sleep-interval", str(sleep_max),
        "--retries", "2",
        "--fragment-retries", "2",
        "--download-archive", str(archive_file),
        "-o", str(out_template),
    ]
    # For YouTube, subtitles are fetched separately via youtube-transcript-api to avoid yt-dlp timedtext 429 aborts
    if not is_yt:
        cmd.extend(["--write-subs", "--sub-langs", "en,-live_chat", "--sub-format", "vtt/srt/best"])
    js_rt = _find_js_runtime()
    if js_rt:
        cmd.extend(["--js-runtimes", js_rt, "--remote-components", "ejs:github"])
    if proxy_url:
        cmd.extend(["--proxy", proxy_url])
    if cookies_file and Path(cookies_file).is_file():
        cmd.extend(["--cookies", cookies_file])
    cmd.append(url)
    return cmd


def _download_direct_file(url: str, dest: Path, proxy_url: str | None = None, timeout: int = 120) -> Path:
    dest.parent.mkdir(parents=True, exist_ok=True)
    handlers: list[Any] = []
    if proxy_url:
        handlers.append(urllib.request.ProxyHandler({"http": proxy_url, "https": proxy_url}))
    opener = urllib.request.build_opener(*handlers)
    req = urllib.request.Request(url, headers={"User-Agent": "VideoQA-HardSourcing/1.0"})
    with opener.open(req, timeout=timeout) as resp, dest.open("wb") as out:
        shutil.copyfileobj(resp, out, length=1024 * 256)
    return dest


def download_approved(
    db: SourcingDB,
    platform: str = "all",
    category_en: str | None = None,
    subcategory_en: str | None = None,
    limit: int = 10,
    download_dir: Path | None = None,
    proxy: str | None = None,
    proxy_file: str | None = None,
    proxy_mode: str = "auto",
    cookies_file: str | None = None,
    rate_limit: str | None = None,
    sleep_min: float | None = None,
    sleep_max: float | None = None,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Download approved candidates.

    proxy_mode:
      - 'auto' (default): try direct connection first; automatically retry via Mihomo/residential proxy on rate-limit/bot/network errors.
      - 'direct': never use proxy.
      - 'always': always route through proxy pool.
    """
    ytdlp_bin = _find_ytdlp()
    if not ytdlp_bin and not dry_run:
        raise RuntimeError("yt-dlp binary not found in PATH.")

    out_root = download_dir or get_download_dir()
    out_root.mkdir(parents=True, exist_ok=True)
    archive_file = out_root / "ytdlp_archive.txt"

    proxies = [] if proxy_mode == "direct" else load_proxy_pool(proxy=proxy, proxy_file=proxy_file)
    cookies = cookies_file or os.environ.get("YTDLP_COOKIES_FILE", "").strip() or None
    rl = rate_limit or os.environ.get("YTDLP_RATE_LIMIT", "2M")
    smin = sleep_min if sleep_min is not None else float(os.environ.get("YTDLP_SLEEP_MIN", "3"))
    smax = sleep_max if sleep_max is not None else float(os.environ.get("YTDLP_SLEEP_MAX", "8"))

    rows = db.fetch_candidates(
        statuses=["approved_for_download"],
        platform=platform,
        category_en=category_en,
        subcategory_en=subcategory_en,
        limit=limit,
        order_by="screen_score DESC, id ASC",
    )

    stats = {"attempted": 0, "downloaded": 0, "failed": 0, "dup_sha256": 0, "proxy_fallbacks": 0, "proxy_mode": proxy_mode}

    for idx, row in enumerate(rows):
        stats["attempted"] += 1
        fallback_proxy = proxies[idx % len(proxies)] if proxies else None
        initial_proxy = fallback_proxy if proxy_mode == "always" else None

        cat_dir = out_root / _safe_slug(row.get("category_en") or "Uncategorized") / _safe_slug(row.get("subcategory_en") or "General")
        cat_dir.mkdir(parents=True, exist_ok=True)

        base_name = f"{row['platform']}_{_safe_slug(row['source_id'], 40)}"
        out_tpl = cat_dir / f"{base_name}.%(ext)s"
        extra = {}
        try:
            extra = json.loads(row.get("extra_json") or "{}")
        except json.JSONDecodeError:
            extra = {}

        direct_mp4 = str(extra.get("direct_mp4_url") or "")
        direct_sub = str(extra.get("direct_sub_url") or "")
        use_direct = row["platform"] in ("nasa_svs", "archive_org") and direct_mp4.lower().endswith(".mp4")

        if dry_run:
            if use_direct:
                print(f"[DRY-RUN DIRECT] id={row['id']} mode={proxy_mode} initial_proxy={initial_proxy} fallback={fallback_proxy} url={direct_mp4}")
            else:
                cmd = build_ytdlp_command(
                    ytdlp_bin or "yt-dlp", row["raw_url"], out_tpl, archive_file,
                    proxy_url=initial_proxy, cookies_file=cookies, rate_limit=rl, sleep_min=smin, sleep_max=smax,
                )
                print(f"[DRY-RUN YT-DLP] id={row['id']} mode={proxy_mode} fallback={fallback_proxy} cmd={' '.join(cmd)}")
            continue

        def _try_fetch(use_proxy: str | None) -> tuple[Path | None, Path | None, str]:
            vf: Path | None = None
            sf: Path | None = None
            err = ""
            try:
                if use_direct:
                    dest_mp4 = cat_dir / f"{base_name}.mp4"
                    _download_direct_file(direct_mp4, dest_mp4, proxy_url=use_proxy)
                    vf = dest_mp4
                    if direct_sub:
                        ext = ".vtt" if direct_sub.lower().endswith(".vtt") else ".srt"
                        try:
                            sf = _download_direct_file(direct_sub, cat_dir / f"{base_name}.en{ext}", proxy_url=use_proxy)
                        except Exception:
                            sf = None
                else:
                    cmd = build_ytdlp_command(
                        ytdlp_bin, row["raw_url"], out_tpl, archive_file,
                        proxy_url=use_proxy, cookies_file=cookies, rate_limit=rl, sleep_min=smin, sleep_max=smax,
                    )
                    try:
                        proc = subprocess.run(cmd, capture_output=True, text=True, check=False, timeout=180)
                        if proc.returncode != 0:
                            err = (proc.stderr or proc.stdout or "yt-dlp non-zero exit").strip()[-350:]
                    except subprocess.TimeoutExpired:
                        err = "TIMEOUT_180S_EXCEEDED"
                        for part in cat_dir.glob(f"{base_name}*.part*"):
                            part.unlink(missing_ok=True)
                    for ext in (".mp4", ".mkv", ".webm"):
                        cand_p = cat_dir / f"{base_name}{ext}"
                        if cand_p.is_file() and cand_p.stat().st_size > 0:
                            vf = cand_p
                            break
                    for sp in cat_dir.glob(f"{base_name}*.vtt"):
                        sf = sp
                        break
                    if not sf:
                        for sp in cat_dir.glob(f"{base_name}*.srt"):
                            sf = sp
                            break
            except Exception as exc:
                err = str(exc)[:300]
            return vf, sf, err

        print(f"[START {idx+1}/{len(rows)}] id={row['id']} {row['platform']}:{row['source_id']} | {row['title'][:50]}", flush=True)
        video_file, sub_file, err_msg = _try_fetch(initial_proxy)
        if not (video_file and video_file.is_file()) and proxy_mode == "auto" and fallback_proxy and initial_proxy is None:
            low_err = err_msg.lower()
            if any(tok in low_err for tok in ("429", "403", "bot", "sign in", "rate", "timeout", "timed out", "connection", "reset", "unreachable", "http error", "impersonat", "nsig", "blocked", "unavailable")):
                print(f"[PROXY-FALLBACK] id={row['id']} direct failed ({err_msg[:90]}), retrying via {fallback_proxy}", flush=True)
                stats["proxy_fallbacks"] += 1
                video_file, sub_file, err_msg = _try_fetch(fallback_proxy)

        if video_file and video_file.is_file():
            # Download direct official caption URL (e.g. PeerTube /api/v1/videos/<uuid>/captions) if yt-dlp missed it
            if not sub_file and direct_sub:
                ext = ".vtt" if direct_sub.lower().endswith(".vtt") else ".srt"
                try:
                    sub_file = _download_direct_file(direct_sub, cat_dir / f"{base_name}.en{ext}", proxy_url=initial_proxy)
                except Exception:
                    sub_file = None
            # For YouTube URLs, fetch timed .en.vtt via youtube-transcript-api (direct first, fallback to Mihomo proxy on 429/IP block)
            if not sub_file and ("youtube.com" in row["raw_url"] or "youtu.be" in row["raw_url"]):
                sub_file = write_youtube_vtt_via_transcript_api(row["source_id"], cat_dir / f"{base_name}.en.vtt", proxy_url=None)
                if not sub_file and fallback_proxy:
                    sub_file = write_youtube_vtt_via_transcript_api(row["source_id"], cat_dir / f"{base_name}.en.vtt", proxy_url=fallback_proxy)
            is_unique, digest, dup_reason = db.register_file_sha256(row["id"], video_file)
            if not is_unique:
                stats["dup_sha256"] += 1
                print(f"[DUP-SHA256] id={row['id']} {video_file.name} -> {dup_reason}", flush=True)
            else:
                db.update_candidate(
                    row["id"],
                    {
                        "status": "downloaded",
                        "local_video_path": str(video_file),
                        "local_sub_path": str(sub_file) if sub_file else "",
                        "file_sha256": digest,
                    },
                )
                stats["downloaded"] += 1
                print(f"[DOWNLOADED] id={row['id']} {video_file.name} ({video_file.stat().st_size/1048576:.1f} MB)", flush=True)
        else:
            stats["failed"] += 1
            db.update_candidate(
                row["id"],
                {"status": "download_failed", "reject_reason": err_msg or "DOWNLOAD_NO_FILE"},
            )
            print(f"[FAILED] id={row['id']} {row['platform']}:{row['source_id']} -> {err_msg[:150]}", flush=True)

        if idx + 1 < len(rows) and smin > 0:
            time.sleep(random.uniform(smin, max(smin, smax)))

    db.log_run(
        stage="download",
        source=platform,
        category_en=category_en or "",
        subcategory_en=subcategory_en or "",
        inserted=stats["downloaded"],
        dup_skipped=stats["dup_sha256"],
        rejected=stats["failed"],
        notes=f"attempted={stats['attempted']}, mode={proxy_mode}, fallbacks={stats['proxy_fallbacks']}, rate_limit={rl}",
    )
    return stats
