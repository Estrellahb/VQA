"""Shared HTTP client (with Mihomo proxy support) and base candidate adapter."""

from __future__ import annotations

import json
import re
import urllib.error
import urllib.parse
import urllib.request
from typing import Any

USER_AGENT = "VideoQA-HardSourcing/1.0 (+https://github.com/yt-dlp/yt-dlp)"


def http_get_json(
    url: str,
    params: dict[str, Any] | None = None,
    headers: dict[str, str] | None = None,
    proxy_url: str | None = None,
    timeout: int = 25,
) -> Any:
    if params:
        qs = urllib.parse.urlencode(params, doseq=True)
        sep = "&" if "?" in url else "?"
        url = f"{url}{sep}{qs}"

    req_headers = {"User-Agent": USER_AGENT, "Accept": "application/json"}
    if headers:
        req_headers.update(headers)
    req = urllib.request.Request(url, headers=req_headers)

    handlers: list[Any] = []
    if proxy_url:
        handlers.append(urllib.request.ProxyHandler({"http": proxy_url, "https": proxy_url}))
    opener = urllib.request.build_opener(*handlers)
    with opener.open(req, timeout=timeout) as resp:
        raw = resp.read().decode("utf-8", errors="replace")
    return json.loads(raw)


def parse_iso8601_duration(dur: str) -> float | None:
    """Convert YouTube ISO-8601 duration (e.g. PT8M42S) to seconds."""
    if not dur:
        return None
    m = re.fullmatch(r"P(?:(\d+)D)?T?(?:(\d+)H)?(?:(\d+)M)?(?:(\d+)S)?", dur.strip())
    if not m:
        return None
    days, hours, mins, secs = (int(x or 0) for x in m.groups())
    return float(days * 86400 + hours * 3600 + mins * 60 + secs)


def parse_hms_duration(val: Any) -> float | None:
    """Convert numeric seconds or HH:MM:SS / MM:SS string to seconds."""
    if val is None or val == "":
        return None
    if isinstance(val, (int, float)):
        return float(val)
    s = str(val).strip()
    try:
        return float(s)
    except ValueError:
        pass
    parts = s.split(":")
    if len(parts) == 2:
        try:
            return float(int(parts[0]) * 60 + float(parts[1]))
        except ValueError:
            return None
    if len(parts) == 3:
        try:
            return float(int(parts[0]) * 3600 + int(parts[1]) * 60 + float(parts[2]))
        except ValueError:
            return None
    return None
