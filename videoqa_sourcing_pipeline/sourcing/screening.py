"""Zero-video-bandwidth pre-download screening (title + subtitle redlines, WPM, Plan C+ scoring)."""

from __future__ import annotations

import json
import math
import re
from typing import Any

from sourcing.config import load_redlines
from sourcing.db import SourcingDB


def _scan_terms(text: str, terms: list[str]) -> list[str]:
    low = (text or "").lower()
    return [t for t in terms if t in low]


def estimate_english_ratio(text: str) -> float:
    tokens = re.findall(r"[A-Za-z]+|[\u4e00-\u9fff]|[^\sA-Za-z0-9\W]+", text or "")
    if not tokens:
        return 1.0
    ascii_alpha = sum(1 for t in tokens if re.fullmatch(r"[A-Za-z]+", t))
    return round(ascii_alpha / len(tokens), 3)


def score_metadata(cand: dict[str, Any], redlines: dict[str, Any] | None = None) -> dict[str, Any]:
    """Evaluate title, duration, captions, and visual-process signals before downloading."""
    rl = redlines or load_redlines()
    title = str(cand.get("title") or "")
    channel = str(cand.get("channel") or "")
    category = str(cand.get("category_en") or "")
    dur = cand.get("duration_sec")
    warnings: list[str] = []
    rejects: list[str] = []
    score = 50.0

    # 0. Zero-token channel & ASMR/no-talking & TV-watermark source-level blacklist
    ch_hits = _scan_terms(channel, rl.get("channel_blacklist") or [])
    if ch_hits:
        rejects.append(f"CHANNEL_BLACKLIST({','.join(ch_hits[:3])})")

    tv_hits = _scan_terms(f"{channel} {title}", rl.get("watermark_tv_channel_patterns") or [])
    if tv_hits:
        rejects.append(f"CHANNEL_TV_WATERMARK_RISK({','.join(tv_hits[:3])})")

    asmr_terms = list(rl.get("no_speech_asmr_blacklist") or [])
    # Block 'silent' outside Performance/Sketches & Film & TV/Short Films where classic silent comedy may be evaluated separately
    if category not in ("Performance", "Film & TV"):
        asmr_terms.append("silent")
    asmr_hits = _scan_terms(title, asmr_terms)
    if asmr_hits:
        rejects.append(f"TITLE_ASMR_NO_TALKING({','.join(asmr_hits[:3])})")

    # Trusted museum / university / nonprofit institutional bonus (+25 pts), plus +10 extra for empirically 100%-clean gold channels
    nonprofit_hits = _scan_terms(f"{channel} {title}", rl.get("trusted_nonprofit_channels") or [])
    if nonprofit_hits:
        score += 25.0
    gold_hits = _scan_terms(f"{channel} {title}", rl.get("gold_verified_channels") or [])
    if gold_hits:
        score += 10.0

    # End-card corporate sponsor risk (e.g., Nikon Digital Content Partner / Natixis outro cards: require mandatory last-25s frame check)
    endcard_hits = _scan_terms(f"{channel} {title}", rl.get("channel_endcard_sponsor_risk") or [])
    if endcard_hits:
        score -= 20.0
        warnings.append(f"CHANNEL_ENDCARD_SPONSOR_RISK({','.join(endcard_hits[:3])})")

    # 1. Hard redlines in title
    vio = _scan_terms(title, rl["violence_redline_terms"])
    sex = _scan_terms(title, rl["sexual_redline_terms"])
    if vio:
        rejects.append(f"TITLE_VIOLENCE_REDLINE({','.join(vio[:3])})")
    if sex:
        rejects.append(f"TITLE_SEXUAL_REDLINE({','.join(sex[:3])})")

    low_vis = _scan_terms(title, rl["title_low_visual_blacklist"])
    if low_vis:
        rejects.append(f"TITLE_LOW_VISUAL_FORMAT({','.join(low_vis[:3])})")

    # 2. Duration check
    if dur is not None:
        d = float(dur)
        if d < rl["duration_min_sec"] or d > rl["duration_max_sec"]:
            rejects.append(f"DURATION_OUT_OF_RANGE({d:.0f}s)")
        elif rl["sweet_spot_min_sec"] <= d <= rl["sweet_spot_max_sec"]:
            score += 15.0
        else:
            score += 5.0
            warnings.append(f"DURATION_OUTSIDE_SWEET_SPOT({d:.0f}s)")

    # 3. Positive process-rich DNA signals
    pos_hits = _scan_terms(title, rl["positive_process_signals"])
    if pos_hits:
        score += min(25.0, 8.0 * len(pos_hits))

    # 4. Caption & source bonuses
    if cand.get("has_en_captions"):
        score += 10.0
    if cand.get("caption_type") == "manual":
        score += 8.0
    if cand.get("platform") in ("pbs", "nasa_svs", "peertube"):
        score += 6.0

    return {
        "pass": len(rejects) == 0,
        "score": round(score, 2),
        "rejects": rejects,
        "warnings": warnings,
        "positive_hits": pos_hits,
    }


def fetch_youtube_transcript(video_id: str, proxy_url: str | None = None) -> tuple[str | None, str, str]:
    """Fetch English transcript via youtube-transcript-api without downloading video bytes.

    Returns (text, caption_type, error_msg).
    """
    try:
        from youtube_transcript_api import YouTubeTranscriptApi
    except ImportError:
        return None, "unknown", "youtube-transcript-api not installed (pip install youtube-transcript-api)"

    proxies = {"http": proxy_url, "https": proxy_url} if proxy_url else None
    try:
        # Support youtube-transcript-api >= 1.x (instance API) and 0.6.x (class API)
        if hasattr(YouTubeTranscriptApi, "list_transcripts"):
            tlist = YouTubeTranscriptApi.list_transcripts(video_id, proxies=proxies)
            cap_type = "manual"
            try:
                tr = tlist.find_manually_created_transcript(["en", "en-US", "en-GB"])
            except Exception:
                cap_type = "auto"
                tr = tlist.find_generated_transcript(["en", "en-US", "en-GB"])
            items = tr.fetch()
            text = " ".join(
                (it["text"] if isinstance(it, dict) else getattr(it, "text", ""))
                for it in items
            )
            return re.sub(r"\s+", " ", text).strip(), cap_type, ""

        # v1.x API
        proxy_cfg = None
        if proxy_url:
            try:
                from youtube_transcript_api.proxies import GenericProxyConfig
                proxy_cfg = GenericProxyConfig(http_url=proxy_url, https_url=proxy_url)
            except Exception:
                proxy_cfg = None
        api = YouTubeTranscriptApi(proxy_config=proxy_cfg) if proxy_cfg else YouTubeTranscriptApi()
        tlist = api.list(video_id)
        cap_type = "manual"
        try:
            tr = tlist.find_manually_created_transcript(["en", "en-US", "en-GB"])
        except Exception:
            cap_type = "auto"
            tr = tlist.find_generated_transcript(["en", "en-US", "en-GB"])
        fetched = tr.fetch()
        text = " ".join(getattr(sn, "text", "") for sn in fetched)
        return re.sub(r"\s+", " ", text).strip(), cap_type, ""
    except Exception as exc:
        return None, "unknown", str(exc)[:220]


def evaluate_transcript(
    text: str,
    duration_sec: float | None,
    redlines: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Screen transcript for violence/sexual redlines, English ratio, and WPM density."""
    rl = redlines or load_redlines()
    rejects: list[str] = []
    warnings: list[str] = []
    delta = 0.0

    words = re.findall(r"[A-Za-z0-9']+", text or "")
    wc = len(words)
    en_ratio = estimate_english_ratio(text)
    if wc >= 20 and en_ratio < rl["min_english_ratio"]:
        rejects.append(f"LOW_ENGLISH_RATIO({en_ratio:.2f} < {rl['min_english_ratio']})")

    sex_hits = _scan_terms(text, rl["sexual_redline_terms"])
    vio_hits = _scan_terms(text, rl["subtitle_violence_terms"])
    if sex_hits:
        rejects.append(f"SUBTITLE_SEXUAL_REDLINE({','.join(sex_hits[:5])})")
    if vio_hits:
        rejects.append(f"SUBTITLE_VIOLENCE_REDLINE({','.join(vio_hits[:5])})")

    # Mid-roll commercial sponsor overlay risk (e.g. Offerpad.com / Squarespace URL overlays)
    sponsor_hits = _scan_terms(text, rl.get("sponsor_ad_subtitle_signals") or [])
    if sponsor_hits:
        warnings.append(f"SPONSOR_AD_OVERLAY_RISK({','.join(sponsor_hits[:3])})")
        delta -= 15.0

    wpm = None
    if duration_sec and duration_sec > 0 and wc > 0:
        wpm = round(wc / (float(duration_sec) / 60.0), 1)
        if wpm > rl["max_wpm_reject"]:
            rejects.append(f"EXTREME_SPEECH_DENSITY({wpm} WPM > {rl['max_wpm_reject']})")
        elif wpm > rl["max_wpm_warning"]:
            warnings.append(f"HIGH_SPEECH_DENSITY({wpm} WPM > {rl['max_wpm_warning']})")
            delta -= 15.0
        elif 40.0 <= wpm <= 145.0:
            # Sweet spot: narrated enough for English compliance, sparse enough for visual excess
            delta += 12.0
        elif wpm < 15.0:
            warnings.append(f"VERY_SPARSE_SPEECH({wpm} WPM, verify English content requirement)")

    return {
        "pass": len(rejects) == 0,
        "word_count": wc,
        "wpm": wpm,
        "english_ratio": en_ratio,
        "score_delta": delta,
        "rejects": rejects,
        "warnings": warnings,
        "snippet": (text or "")[:320],
    }


def screen_and_approve(
    db: SourcingDB,
    platform: str = "all",
    category_en: str | None = None,
    subcategory_en: str | None = None,
    top_percent: float = 10.0,
    min_approve: int = 1,
    proxy_url: str | None = None,
    limit: int = 200,
) -> dict[str, Any]:
    """Screen discovered candidates (using youtube-transcript-api for YouTube) and approve only top N%."""
    rl = load_redlines()
    rows = db.fetch_candidates(
        statuses=["discovered"],
        platform=platform,
        category_en=category_en,
        subcategory_en=subcategory_en,
        limit=limit,
        order_by="id ASC",
    )

    passed_pool: list[tuple[float, int]] = []
    rejected_cnt = 0
    screened_cnt = 0

    for row in rows:
        screened_cnt += 1
        meta_eval = score_metadata(row, rl)
        total_score = meta_eval["score"]
        rejects = list(meta_eval["rejects"])
        warnings = list(meta_eval["warnings"])

        wpm = None
        wc = None
        snippet = ""
        cap_type = row.get("caption_type") or "unknown"
        has_en = bool(row.get("has_en_captions"))

        if not rejects and row["platform"] == "youtube":
            text, ctype, err = fetch_youtube_transcript(row["source_id"], proxy_url=proxy_url)
            if text:
                has_en = True
                cap_type = ctype
                if ctype == "manual":
                    total_score += 10.0
                tr_eval = evaluate_transcript(text, row.get("duration_sec"), rl)
                wpm = tr_eval["wpm"]
                wc = tr_eval["word_count"]
                snippet = tr_eval["snippet"]
                total_score += tr_eval["score_delta"]
                rejects.extend(tr_eval["rejects"])
                warnings.extend(tr_eval["warnings"])
            else:
                warnings.append(f"TRANSCRIPT_UNAVAILABLE({err[:100]})")
                total_score -= 10.0

        if rejects:
            rejected_cnt += 1
            db.update_candidate(
                row["id"],
                {
                    "status": "sub_rejected",
                    "screen_score": round(total_score, 2),
                    "wpm": wpm,
                    "transcript_word_count": wc,
                    "transcript_snippet": snippet,
                    "caption_type": cap_type,
                    "has_en_captions": 1 if has_en else 0,
                    "reject_reason": "; ".join(rejects),
                    "warnings_json": json.dumps(warnings, ensure_ascii=False),
                },
            )
        else:
            db.update_candidate(
                row["id"],
                {
                    "status": "sub_screened",
                    "screen_score": round(total_score, 2),
                    "wpm": wpm,
                    "transcript_word_count": wc,
                    "transcript_snippet": snippet,
                    "caption_type": cap_type,
                    "has_en_captions": 1 if has_en else 0,
                    "warnings_json": json.dumps(warnings, ensure_ascii=False),
                },
            )
            passed_pool.append((total_score, row["id"]))

    # Select only top N% of screened survivors for download
    passed_pool.sort(key=lambda x: (-x[0], x[1]))
    approved_cnt = 0
    if passed_pool:
        k = max(min_approve, math.ceil(len(passed_pool) * (max(1.0, min(100.0, top_percent)) / 100.0)))
        for _, cid in passed_pool[:k]:
            db.update_candidate(cid, {"status": "approved_for_download"})
            approved_cnt += 1

    db.log_run(
        stage="screen_subs",
        source=platform,
        category_en=category_en or "",
        subcategory_en=subcategory_en or "",
        inserted=approved_cnt,
        rejected=rejected_cnt,
        notes=f"screened={screened_cnt}, survivors={len(passed_pool)}, top_percent={top_percent}%",
    )

    return {
        "screened": screened_cnt,
        "survivors": len(passed_pool),
        "rejected": rejected_cnt,
        "approved_for_download": approved_cnt,
        "top_percent": top_percent,
    }
