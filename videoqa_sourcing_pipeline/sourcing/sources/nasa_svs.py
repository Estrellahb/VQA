"""[Source 4] NASA Images & Video Library + NASA SVS official free API (Public Domain, zero watermark)."""

from __future__ import annotations

from typing import Any

from sourcing.sources.base import http_get_json

NASA_SEARCH_API = "https://images-api.nasa.gov/search"


def _resolve_nasa_assets(collection_url: str, proxy_url: str | None = None) -> tuple[str, str]:
    """Return best MP4 direct URL and subtitle (.srt/.vtt) URL from NASA asset manifest."""
    if not collection_url:
        return "", ""
    try:
        urls = http_get_json(collection_url, proxy_url=proxy_url, timeout=15)
    except Exception:
        return "", ""
    if not isinstance(urls, list):
        return "", ""

    mp4s = [u for u in urls if isinstance(u, str) and u.lower().endswith(".mp4")]
    subs = [u for u in urls if isinstance(u, str) and u.lower().endswith((".srt", ".vtt"))]

    best_mp4 = ""
    for pref in ("~orig.mp4", "~large.mp4", "~medium.mp4", ".mp4"):
        for u in mp4s:
            if pref in u.lower():
                best_mp4 = u
                break
        if best_mp4:
            break
    best_sub = subs[0] if subs else ""
    return best_mp4, best_sub


def discover_nasa(
    query: str,
    category_en: str,
    subcategory_en: str,
    limit: int = 25,
    proxy_url: str | None = None,
    resolve_assets: bool = True,
) -> list[dict[str, Any]]:
    """Query NASA official free Video API (Public Domain, no API key required)."""
    results: list[dict[str, Any]] = []
    page = 1

    while len(results) < limit:
        params = {
            "q": query,
            "media_type": "video",
            "page": page,
            "page_size": min(50, max(10, limit)),
        }
        data = http_get_json(NASA_SEARCH_API, params=params, proxy_url=proxy_url)
        items = ((data.get("collection") or {}).get("items")) or []
        if not items:
            break

        for it in items:
            dlist = it.get("data") or []
            if not dlist:
                continue
            meta = dlist[0]
            nasa_id = str(meta.get("nasa_id") or "").strip()
            if not nasa_id:
                continue
            title = str(meta.get("title") or nasa_id)
            href = str(it.get("href") or "")
            mp4_url, sub_url = ("", "")
            if resolve_assets and href:
                mp4_url, sub_url = _resolve_nasa_assets(href, proxy_url=proxy_url)

            raw_url = mp4_url or f"https://images.nasa.gov/details/{nasa_id}"
            results.append(
                {
                    "platform": "nasa_svs",
                    "source_id": nasa_id,
                    "raw_url": raw_url,
                    "title": title,
                    "channel": str(meta.get("center") or "NASA"),
                    "category_en": category_en,
                    "subcategory_en": subcategory_en,
                    "duration_sec": None,  # verified accurately during prefilter
                    "license": "Public Domain (NASA)",
                    "published_at": str(meta.get("date_created") or ""),
                    "has_en_captions": bool(sub_url),
                    "caption_type": "manual" if sub_url else "unknown",
                    "extra": {
                        "query": query,
                        "asset_manifest": href,
                        "direct_mp4_url": mp4_url,
                        "direct_sub_url": sub_url,
                        "description_snippet": str(meta.get("description") or "")[:260],
                    },
                }
            )
            if len(results) >= limit:
                break

        page += 1
        if len(items) < params["page_size"]:
            break

    return results
