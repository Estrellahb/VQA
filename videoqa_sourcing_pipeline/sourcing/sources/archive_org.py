"""[Source 5b] Internet Archive (archive.org) official free Advanced Search API."""

from __future__ import annotations

from typing import Any

from sourcing.sources.base import http_get_json, parse_hms_duration

ARCHIVE_SEARCH_API = "https://archive.org/advancedsearch.php"
ARCHIVE_META_API = "https://archive.org/metadata/{identifier}"


def _inspect_archive_item(identifier: str, proxy_url: str | None = None) -> tuple[float | None, str, str]:
    """Fetch metadata for an archive.org item to get exact duration, direct MP4 URL, and subtitle URL."""
    try:
        meta = http_get_json(ARCHIVE_META_API.format(identifier=identifier), proxy_url=proxy_url, timeout=15)
    except Exception:
        return None, "", ""
    files = meta.get("files") or []
    best_mp4 = ""
    best_dur: float | None = None
    best_sub = ""
    for f in files:
        name = str(f.get("name") or "")
        low = name.lower()
        if low.endswith(".mp4") and not best_mp4:
            best_mp4 = f"https://archive.org/download/{identifier}/{name}"
            best_dur = parse_hms_duration(f.get("length"))
        if low.endswith((".srt", ".vtt")) and not best_sub:
            best_sub = f"https://archive.org/download/{identifier}/{name}"
    if best_dur is None:
        best_dur = parse_hms_duration((meta.get("metadata") or {}).get("runtime"))
    return best_dur, best_mp4, best_sub


def discover_archive_org(
    query: str,
    category_en: str,
    subcategory_en: str,
    limit: int = 25,
    proxy_url: str | None = None,
    inspect_files: bool = True,
) -> list[dict[str, Any]]:
    """Query Internet Archive for English movies/educational demos (free, no key)."""
    q_expr = f"({query}) AND mediatype:movies AND (language:eng OR language:English)"
    params: dict[str, Any] = {
        "q": q_expr,
        "fl[]": ["identifier", "title", "creator", "date", "licenseurl", "runtime"],
        "rows": min(60, max(20, limit * 2)),
        "page": 1,
        "output": "json",
    }
    data = http_get_json(ARCHIVE_SEARCH_API, params=params, proxy_url=proxy_url)
    docs = ((data.get("response") or {}).get("docs")) or []

    results: list[dict[str, Any]] = []
    for doc in docs:
        ident = str(doc.get("identifier") or "").strip()
        if not ident:
            continue
        dur = parse_hms_duration(doc.get("runtime"))
        if dur is not None and (dur < 300 or dur > 900):
            continue

        mp4_url, sub_url = "", ""
        if inspect_files:
            f_dur, mp4_url, sub_url = _inspect_archive_item(ident, proxy_url=proxy_url)
            if f_dur is not None:
                dur = f_dur
            if dur is not None and (dur < 300 or dur > 900):
                continue
            if not mp4_url:
                continue

        creator = doc.get("creator")
        if isinstance(creator, list):
            creator = ", ".join(str(x) for x in creator[:2])

        results.append(
            {
                "platform": "archive_org",
                "source_id": ident,
                "raw_url": mp4_url or f"https://archive.org/details/{ident}",
                "title": str(doc.get("title") or ident),
                "channel": str(creator or "Internet Archive"),
                "category_en": category_en,
                "subcategory_en": subcategory_en,
                "duration_sec": dur,
                "license": str(doc.get("licenseurl") or "Internet Archive"),
                "published_at": str(doc.get("date") or ""),
                "has_en_captions": bool(sub_url),
                "caption_type": "manual" if sub_url else "unknown",
                "extra": {
                    "query": query,
                    "details_url": f"https://archive.org/details/{ident}",
                    "direct_mp4_url": mp4_url,
                    "direct_sub_url": sub_url,
                },
            }
        )
        if len(results) >= limit:
            break

    return results
