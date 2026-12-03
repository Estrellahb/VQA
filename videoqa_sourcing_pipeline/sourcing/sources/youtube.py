"""[Source 1] YouTube Data API v3 discovery (zero video bytes) with optional yt-dlp fallback."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from typing import Any

from sourcing.downloader import _find_ytdlp
from sourcing.sources.base import http_get_json, parse_iso8601_duration


def discover_youtube_api(
    query: str,
    category_en: str,
    subcategory_en: str,
    limit: int = 30,
    api_key: str | None = None,
    proxy_url: str | None = None,
    published_after: str | None = None,
    creative_commons_only: bool = False,
) -> list[dict[str, Any]]:
    """Use YouTube Data API v3 search.list + videos.list to fetch IDs and exact durations."""
    key = (api_key or os.environ.get("YOUTUBE_API_KEY") or "").strip()
    if not key:
        raise RuntimeError(
            "YOUTUBE_API_KEY is not configured. Set it in .env.local / env, or pass --ytdlp-fallback."
        )

    results: list[dict[str, Any]] = []
    page_token: str | None = None
    remaining = max(1, limit)

    while remaining > 0:
        batch = min(50, remaining)
        params: dict[str, Any] = {
            "part": "snippet",
            "type": "video",
            "q": query,
            "maxResults": batch,
            "videoDuration": "medium",  # 4 to 20 minutes
            "videoCaption": "closedCaption",
            "videoDefinition": "high",
            "relevanceLanguage": "en",
            "safeSearch": "strict",
            "key": key,
        }
        if published_after:
            params["publishedAfter"] = published_after
        if creative_commons_only:
            params["videoLicense"] = "creativeCommon"
        if page_token:
            params["pageToken"] = page_token

        data = http_get_json("https://www.googleapis.com/youtube/v3/search", params=params, proxy_url=proxy_url)
        items = data.get("items") or []
        if not items:
            break

        video_ids = [it["id"]["videoId"] for it in items if (it.get("id") or {}).get("videoId")]
        if not video_ids:
            break

        # Fetch exact duration, caption flag, definition via videos.list (only 1 quota unit per 50 IDs!)
        vdata = http_get_json(
            "https://www.googleapis.com/youtube/v3/videos",
            params={"part": "snippet,contentDetails,status", "id": ",".join(video_ids), "key": key},
            proxy_url=proxy_url,
        )
        for v in vdata.get("items") or []:
            vid = v.get("id")
            snip = v.get("snippet") or {}
            cd = v.get("contentDetails") or {}
            st = v.get("status") or {}
            dur = parse_iso8601_duration(cd.get("duration") or "")
            if dur is not None and (dur < 300 or dur > 900):
                continue
            results.append(
                {
                    "platform": "youtube",
                    "source_id": vid,
                    "raw_url": f"https://www.youtube.com/watch?v={vid}",
                    "title": snip.get("title") or "",
                    "channel": snip.get("channelTitle") or "",
                    "category_en": category_en,
                    "subcategory_en": subcategory_en,
                    "duration_sec": dur,
                    "height": 720 if cd.get("definition") == "hd" else 480,
                    "license": st.get("license") or "",
                    "published_at": snip.get("publishedAt") or "",
                    "has_en_captions": cd.get("caption") == "true",
                    "caption_type": "unknown",
                    "extra": {"query": query, "default_audio_lang": snip.get("defaultAudioLanguage", "")},
                }
            )
            if len(results) >= limit:
                return results

        remaining -= len(items)
        page_token = data.get("nextPageToken")
        if not page_token:
            break

    return results


def discover_youtube_ytdlp(
    query: str,
    category_en: str,
    subcategory_en: str,
    limit: int = 25,
    proxy_url: str | None = None,
) -> list[dict[str, Any]]:
    """Fallback metadata-only discovery via yt-dlp ytsearch (no video download)."""
    ytdlp = _find_ytdlp()
    if not ytdlp:
        raise RuntimeError("yt-dlp binary not found in PATH.")

    cmd = [ytdlp, "--flat-playlist", "--dump-json", "--no-warnings", f"ytsearch{limit}:{query}"]
    if proxy_url:
        cmd.extend(["--proxy", proxy_url])

    proc = subprocess.run(cmd, capture_output=True, text=True, check=False)
    results: list[dict[str, Any]] = []
    for line in proc.stdout.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
        except json.JSONDecodeError:
            continue
        vid = obj.get("id")
        if not vid:
            continue
        dur = obj.get("duration")
        if dur is not None and (dur < 300 or dur > 900):
            continue
        results.append(
            {
                "platform": "youtube",
                "source_id": str(vid),
                "raw_url": obj.get("url") if str(obj.get("url", "")).startswith("http") else f"https://www.youtube.com/watch?v={vid}",
                "title": obj.get("title") or "",
                "channel": obj.get("channel") or obj.get("uploader") or "",
                "category_en": category_en,
                "subcategory_en": subcategory_en,
                "duration_sec": float(dur) if dur is not None else None,
                "published_at": str(obj.get("upload_date") or ""),
                "has_en_captions": False,
                "caption_type": "unknown",
                "extra": {"query": query, "via": "ytdlp_flat_search"},
            }
        )
    return results
