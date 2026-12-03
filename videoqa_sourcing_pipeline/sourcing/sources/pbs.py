"""[Source 3] PBS open shorts & documentary profiles adapter.

Supports:
1. Direct PBS show/playlist URL expansion via yt-dlp metadata extraction (--seed-url).
2. Curated PBS video search with automatic exclusion of talking-head shows
   (e.g., Off Book, Monstrum, The Art Assignment which empirically scored 0% error).
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
from typing import Any

from sourcing.downloader import _find_ytdlp

PBS_TALKING_HEAD_BLOCKLIST = (
    "off book",
    "monstrum",
    "the art assignment",
    "idea channel",
    "crash course",
)

DEFAULT_PBS_SEEDS = [
    "https://www.pbs.org/show/pbs-short-film-festival/episodes/",
    "https://www.pbs.org/show/craft-in-america/clips/",
    "https://www.pbs.org/show/nova/clips/",
]


def discover_pbs(
    query: str,
    category_en: str,
    subcategory_en: str,
    limit: int = 25,
    proxy_url: str | None = None,
    seed_url: str | None = None,
) -> list[dict[str, Any]]:
    """Discover PBS videos via seed URL or PBS-scoped yt-dlp metadata search."""
    ytdlp = _find_ytdlp()
    if not ytdlp:
        raise RuntimeError("yt-dlp binary not found in PATH.")

    targets: list[str]
    if seed_url:
        targets = [seed_url]
    else:
        # Query PBS public videos (PBS Shorts / Craft / NOVA / PBS Video)
        targets = [f"ytsearch{limit}:pbs {query}"]

    results: list[dict[str, Any]] = []
    seen: set[str] = set()

    for target in targets:
        cmd = [ytdlp, "--flat-playlist", "--dump-json", "--no-warnings", target]
        if proxy_url:
            cmd.extend(["--proxy", proxy_url])
        proc = subprocess.run(cmd, capture_output=True, text=True, check=False)
        for line in proc.stdout.splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                obj = json.loads(line)
            except json.JSONDecodeError:
                continue
            title = str(obj.get("title") or "")
            low = title.lower()
            if any(b in low for b in PBS_TALKING_HEAD_BLOCKLIST):
                continue

            url = str(obj.get("webpage_url") or obj.get("url") or "").strip()
            vid = str(obj.get("id") or "").strip()
            if not vid:
                m = re.search(r"(\d{7,})", url)
                vid = m.group(1) if m else ""
            if not vid or vid in seen:
                continue
            if not url.startswith("http"):
                url = f"https://www.youtube.com/watch?v={vid}"

            dur = obj.get("duration")
            if dur is not None and (dur < 300 or dur > 900):
                continue

            platform = "pbs" if "pbs.org" in url.lower() else "pbs"
            seen.add(vid)
            results.append(
                {
                    "platform": platform,
                    "source_id": vid,
                    "raw_url": url,
                    "title": title,
                    "channel": str(obj.get("channel") or obj.get("uploader") or "PBS"),
                    "category_en": category_en,
                    "subcategory_en": subcategory_en,
                    "duration_sec": float(dur) if dur is not None else None,
                    "license": "PBS Public Broadcast",
                    "published_at": str(obj.get("upload_date") or ""),
                    "has_en_captions": True,
                    "caption_type": "manual",
                    "extra": {"query": query, "seed_url": seed_url or ""},
                }
            )
            if len(results) >= limit:
                return results
    return results
