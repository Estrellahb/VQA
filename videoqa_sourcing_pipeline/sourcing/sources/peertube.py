"""[Source 2] PeerTube Sepia Search federated REST API (free, zero anti-bot, CC-friendly)."""

from __future__ import annotations

from typing import Any

from sourcing.sources.base import http_get_json

SEPIA_API = "https://sepiasearch.org/api/v1/search/videos"


def fetch_peertube_en_caption_url(host: str, uuid: str, proxy_url: str | None = None) -> str:
    """Query PeerTube instance /api/v1/videos/<uuid>/captions for an English CC track (0-token gate)."""
    if not host or not uuid:
        return ""
    api_url = f"https://{host}/api/v1/videos/{uuid}/captions"
    try:
        data = http_get_json(api_url, proxy_url=proxy_url, timeout=10)
    except Exception:
        return ""
    for cap in data.get("data") or []:
        lang = str((cap.get("language") or {}).get("id") or "").lower()
        cpath = str(cap.get("captionPath") or "")
        if lang.startswith("en") and cpath:
            return cpath if cpath.startswith("http") else f"https://{host}{cpath}"
    return ""


def discover_peertube(
    query: str,
    category_en: str,
    subcategory_en: str,
    limit: int = 30,
    proxy_url: str | None = None,
    require_captions: bool = False,
    probe_captions: bool = True,
) -> list[dict[str, Any]]:
    """Query Sepia Search with native duration (300-900s), English, and SFW filters."""
    results: list[dict[str, Any]] = []
    start = 0
    page_size = min(50, max(10, limit))

    while len(results) < limit:
        params: dict[str, Any] = {
            "search": query,
            "start": start,
            "count": page_size,
            "durationMin": 300,
            "durationMax": 900,
            "languageOneOf": ["en"],
            "nsfw": "false",
            "sort": "-match",
        }
        if require_captions:
            params["hasCaptions"] = "true"

        data = http_get_json(SEPIA_API, params=params, proxy_url=proxy_url)
        items = data.get("data") or []
        if not items:
            break

        for it in items:
            uuid = str(it.get("uuid") or "").strip()
            url = str(it.get("url") or "").strip()
            if not uuid or not url:
                continue
            dur = it.get("duration")
            if dur is not None and (dur < 300 or dur > 900):
                continue
            lic = (it.get("licence") or {}).get("label") or ""
            acc = it.get("account") or {}
            host = str(acc.get("host") or "")
            ch = (it.get("channel") or {}).get("displayName") or acc.get("displayName") or ""
            en_cap_url = fetch_peertube_en_caption_url(host, uuid, proxy_url=proxy_url) if probe_captions else ""
            has_en_cc = bool(en_cap_url) or bool(require_captions)
            if require_captions and not has_en_cc:
                continue
            results.append(
                {
                    "platform": "peertube",
                    "source_id": uuid,
                    "raw_url": url,
                    "title": it.get("name") or "",
                    "channel": ch,
                    "category_en": category_en,
                    "subcategory_en": subcategory_en,
                    "duration_sec": float(dur) if dur is not None else None,
                    "license": lic,
                    "published_at": it.get("publishedAt") or "",
                    "has_en_captions": has_en_cc,
                    "caption_type": "manual" if en_cap_url else ("embedded" if require_captions else "unknown"),
                    "extra": {
                        "query": query,
                        "host": host,
                        "direct_sub_url": en_cap_url,
                        "description_snippet": str(it.get("description") or "")[:240],
                    },
                }
            )
            if len(results) >= limit:
                break

        start += len(items)
        if len(items) < page_size:
            break

    return results
