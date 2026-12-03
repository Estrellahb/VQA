"""[Source 5a] Vimeo Creative Commons discovery (Official API with token or yt-dlp seed/search fallback)."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from typing import Any

from sourcing.sources.base import http_get_json


def discover_vimeo_cc(
    query: str,
    category_en: str,
    subcategory_en: str,
    limit: int = 25,
    access_token: str | None = None,
    proxy_url: str | None = None,
    seed_url: str | None = None,
) -> list[dict[str, Any]]:
    """Discover Creative Commons / clean Vimeo videos (narrative shorts, one-take MVs, physical comedy)."""
    token = (access_token or os.environ.get("VIMEO_ACCESS_TOKEN") or "").strip()
    if token and not seed_url:
        return _discover_via_api(query, category_en, subcategory_en, limit, token, proxy_url)
    return _discover_via_ytdlp(query, category_en, subcategory_en, limit, proxy_url, seed_url)


def _discover_via_api(
    query: str,
    category_en: str,
    subcategory_en: str,
    limit: int,
    token: str,
    proxy_url: str | None,
) -> list[dict[str, Any]]:
    results: list[dict[str, Any]] = []
    page = 1
    while len(results) < limit:
        params = {
            "query": query,
            "filter": "CC",
            "per_page": min(50, limit),
            "page": page,
            "sort": "relevant",
            "fields": "uri,name,link,duration,width,height,license,created_time,user.name,language",
        }
        data = http_get_json(
            "https://api.vimeo.com/videos",
            params=params,
            headers={"Authorization": f"Bearer {token}"},
            proxy_url=proxy_url,
        )
        items = data.get("data") or []
        if not items:
            break
        for it in items:
            dur = it.get("duration")
            if dur is not None and (dur < 300 or dur > 900):
                continue
            w = it.get("width") or 0
            h = it.get("height") or 0
            if w and h and min(w, h) < 720:
                continue
            uri = str(it.get("uri") or "")
            vid = uri.rstrip("/").split("/")[-1]
            if not vid:
                continue
            results.append(
                {
                    "platform": "vimeo_cc",
                    "source_id": vid,
                    "raw_url": str(it.get("link") or f"https://vimeo.com/{vid}"),
                    "title": str(it.get("name") or ""),
                    "channel": str((it.get("user") or {}).get("name") or ""),
                    "category_en": category_en,
                    "subcategory_en": subcategory_en,
                    "duration_sec": float(dur) if dur is not None else None,
                    "width": w or None,
                    "height": h or None,
                    "license": str(it.get("license") or "CC"),
                    "published_at": str(it.get("created_time") or ""),
                    "has_en_captions": False,
                    "caption_type": "unknown",
                    "extra": {"query": query, "language": it.get("language") or ""},
                }
            )
            if len(results) >= limit:
                break
        page += 1
        if not (data.get("paging") or {}).get("next"):
            break
    return results


def _discover_via_ytdlp(
    query: str,
    category_en: str,
    subcategory_en: str,
    limit: int,
    proxy_url: str | None,
    seed_url: str | None,
) -> list[dict[str, Any]]:
    ytdlp = shutil.which("yt-dlp")
    if not ytdlp:
        raise RuntimeError("yt-dlp binary not found in PATH.")

    target = seed_url or f"https://vimeo.com/search/sort:relevant/filter:cc?q={query.replace(' ', '+')}"
    cmd = [ytdlp, "--flat-playlist", "--dump-json", "--no-warnings", "--playlist-end", str(limit), target]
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
        vid = str(obj.get("id") or "").strip()
        if not vid:
            continue
        dur = obj.get("duration")
        if dur is not None and (dur < 300 or dur > 900):
            continue
        url = str(obj.get("webpage_url") or obj.get("url") or f"https://vimeo.com/{vid}")
        results.append(
            {
                "platform": "vimeo_cc",
                "source_id": vid,
                "raw_url": url,
                "title": str(obj.get("title") or ""),
                "channel": str(obj.get("uploader") or ""),
                "category_en": category_en,
                "subcategory_en": subcategory_en,
                "duration_sec": float(dur) if dur is not None else None,
                "license": "CC",
                "published_at": str(obj.get("upload_date") or ""),
                "has_en_captions": False,
                "caption_type": "unknown",
                "extra": {"query": query, "via": "ytdlp_vimeo"},
            }
        )
        if len(results) >= limit:
            break
    return results
