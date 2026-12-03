"""Bridge screened & downloaded videos directly into the existing authoring work_videos pipeline."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from sourcing.db import SourcingDB, sha256_file

_VQA_ROOT = Path(os.environ.get("VQA_ROOT", str(Path(__file__).resolve().parents[2])))
DEFAULT_AUTHORING_WORK_VIDEOS = _VQA_ROOT / "authoring" / "work_videos"
DEFAULT_CATALOG_SCRIPT = _VQA_ROOT / "authoring" / "VideoQA_同事交接_20261127" / "workflow" / "sourcing" / "catalog.py"
DEFAULT_CATALOG_DB = _VQA_ROOT / "authoring" / "VideoQA_同事交接_20261127" / "workflow" / "shared" / "catalog.sqlite"

CAT_EN_TO_ZH = {
    "Daily Life": "日常生活",
    "Tech & Science": "科技与科学",
    "Music": "音乐",
    "Sports": "体育",
    "Film & TV": "影视",
    "Culture & Politics": "文化与政治",
    "Performance": "表演",
    "Games": "游戏",
}


def _slug(text: str, max_len: int = 36) -> str:
    s = re.sub(r"[^A-Za-z0-9\u4e00-\u9fff_-]+", "_", (text or "").strip())
    return s.strip("_")[:max_len] or "video"


def _ensure_h264_mp4(
    src: Path,
    dest: Path,
    codec: str,
    sub_src: Path | None = None,
    align_start_zero: bool = False,
) -> tuple[Path, bool]:
    """Losslessly remux H.264 MP4 with mov_text English soft subtitles (0 SSIM loss, ~1s), or transcode non-H.264.

    Never burns hard subtitles into video frames. Must run BEFORE catalog reserve / authoring init.
    """
    dest.parent.mkdir(parents=True, exist_ok=True)
    ffmpeg = shutil.which("ffmpeg")
    if codec.lower() == "h264" and src.suffix.lower() == ".mp4":
        if sub_src and sub_src.is_file() and ffmpeg:
            # 1-second lossless stream-copy soft-subtitle muxing (0 SSIM loss, mov_text + English metadata)
            cmd_remux = [
                ffmpeg, "-y", "-hide_banner", "-loglevel", "error",
                "-i", str(src), "-i", str(sub_src),
                "-map", "0:v:0", "-map", "0:a?", "-map", "1:0",
                "-c:v", "copy", "-c:a", "copy", "-c:s", "mov_text",
                "-metadata:s:s:0", "language=eng",
                "-metadata:s:s:0", "title=English",
                "-avoid_negative_ts", "make_zero",
                "-movflags", "+faststart",
                str(dest),
            ]
            p = subprocess.run(cmd_remux, capture_output=True, text=True, check=False)
            if p.returncode == 0 and dest.is_file() and dest.stat().st_size > 0:
                return dest, False
        if align_start_zero and ffmpeg:
            # Losslessly align nonzero video start_time to 0 to avoid 1-frame prefix SSIM false blocks
            cmd_align = [
                ffmpeg, "-y", "-hide_banner", "-loglevel", "error",
                "-i", str(src),
                "-map", "0:v:0", "-map", "0:a?", "-map", "0:s?",
                "-c", "copy", "-avoid_negative_ts", "make_zero", "-movflags", "+faststart",
                str(dest),
            ]
            p = subprocess.run(cmd_align, capture_output=True, text=True, check=False)
            if p.returncode == 0 and dest.is_file() and dest.stat().st_size > 0:
                return dest, False
        if not dest.exists():
            shutil.copy2(src, dest)
        return dest, False

    if not ffmpeg:
        shutil.copy2(src, dest)
        return dest, False

    cmd = [
        ffmpeg, "-y", "-hide_banner", "-loglevel", "error",
        "-i", str(src),
    ]
    if sub_src and sub_src.is_file():
        cmd.extend(["-i", str(sub_src)])
        cmd.extend(["-map", "0:v:0", "-map", "0:a?", "-map", "1:0"])
        cmd.extend(["-c:s", "mov_text", "-metadata:s:s:0", "language=eng", "-metadata:s:s:0", "title=English"])
    else:
        cmd.extend(["-map", "0:v:0", "-map", "0:a?", "-map", "0:s?"])
        cmd.extend(["-c:s", "mov_text"])

    cmd.extend([
        "-c:v", "libx264", "-preset", "fast", "-crf", "20", "-pix_fmt", "yuv420p",
        "-c:a", "aac", "-b:a", "128k", "-avoid_negative_ts", "make_zero", "-movflags", "+faststart",
        str(dest),
    ])
    proc = subprocess.run(cmd, capture_output=True, text=True, check=False)
    if proc.returncode != 0 or not dest.is_file() or dest.stat().st_size == 0:
        # Retry without subtitle mapping if subtitle stream codec was incompatible (e.g. image-based)
        cmd2 = [
            ffmpeg, "-y", "-hide_banner", "-loglevel", "error",
            "-i", str(src),
            "-map", "0:v:0", "-map", "0:a?",
            "-c:v", "libx264", "-preset", "fast", "-crf", "20", "-pix_fmt", "yuv420p",
            "-c:a", "aac", "-b:a", "128k", "-movflags", "+faststart",
            str(dest),
        ]
        subprocess.run(cmd2, capture_output=True, text=True, check=True)
    return dest, True


def _run_catalog_check(
    catalog_script: Path,
    catalog_db: Path,
    candidate_json: Path,
) -> dict[str, Any]:
    """Run existing authoring catalog.py check to verify zero duplicate & fetch neighbor IDs."""
    if not (catalog_script.is_file() and catalog_db.is_file()):
        return {"ran": False, "exact_duplicate": False, "compared_ids": []}
    cmd = ["python3", str(catalog_script), "--db", str(catalog_db), "check", "--candidate", str(candidate_json)]
    proc = subprocess.run(cmd, capture_output=True, text=True, check=False)
    if proc.returncode != 0 or not proc.stdout.strip():
        return {"ran": False, "exact_duplicate": False, "compared_ids": [], "error": proc.stderr.strip()[:200]}
    try:
        data = json.loads(proc.stdout)
    except json.JSONDecodeError:
        return {"ran": False, "exact_duplicate": False, "compared_ids": [], "error": "invalid_json"}
    exact = bool(data.get("exact_duplicates") or data.get("duplicate") or data.get("is_duplicate"))
    neighbors = data.get("similar") or data.get("neighbors") or data.get("nearest") or []
    comp_ids = [str(n.get("id")) for n in neighbors[:3] if isinstance(n, dict) and n.get("id")]
    return {"ran": True, "exact_duplicate": exact, "compared_ids": comp_ids, "raw": data}


def bridge_to_authoring(
    db: SourcingDB,
    batch_name: str | None = None,
    work_videos_root: Path | None = None,
    catalog_script: Path | None = None,
    catalog_db: Path | None = None,
    statuses: list[str] | None = None,
    limit: int = 10,
    transcode_h264: bool = True,
) -> dict[str, Any]:
    """Deliver prefilter-passed videos into <VQA_ROOT>/authoring/work_videos/<batch>/ with authoring handoff artifacts."""
    root = work_videos_root or Path(os.environ.get("AUTHORING_WORK_VIDEOS", str(DEFAULT_AUTHORING_WORK_VIDEOS)))
    cat_script = catalog_script or DEFAULT_CATALOG_SCRIPT
    cat_db = catalog_db or DEFAULT_CATALOG_DB
    tag = batch_name or f"自动采集_{datetime.now(timezone.utc).strftime('%Y%m%d_%H%M')}_{limit}条"
    batch_dir = root / tag
    batch_dir.mkdir(parents=True, exist_ok=True)
    cand_dir = batch_dir / "candidates"
    cand_dir.mkdir(parents=True, exist_ok=True)

    target_statuses = statuses or ["prefilter_pass", "prefilter_review"]
    rows = db.fetch_candidates(
        statuses=target_statuses,
        limit=limit,
        order_by="CASE status WHEN 'prefilter_pass' THEN 0 ELSE 1 END, screen_score DESC, id ASC",
    )

    manifest_items: list[dict[str, Any]] = []
    commands_lines: list[str] = [
        f"# 自动采集批次：{tag}",
        f"# 存放目录：{batch_dir}",
        "# 说明：本批视频已完成 4 层防查重、字幕红线/WPM 初筛、Mihomo 代理拉片、ffprobe/ffmpeg 视觉动态硬筛与 H.264 标准化。",
        "# 诚实性约束：candidate.json 中的 screen/observation_scope 保持 unknown/preview，待出题作者实际全片复看并补齐 10 条短考点后再执行 reserve 与 init。",
        "",
    ]

    bridged = 0
    skipped_dup = 0

    for idx, row in enumerate(rows, start=1):
        src_video = Path(row.get("local_video_path") or "")
        if not src_video.is_file():
            continue
        src_sub = Path(row["local_sub_path"]) if row.get("local_sub_path") else None
        if src_sub and not src_sub.is_file():
            src_sub = None

        cat_en = row.get("category_en") or "Daily Life"
        sub_en = row.get("subcategory_en") or ""
        cat_zh = CAT_EN_TO_ZH.get(cat_en, cat_en)

        # Preserve traditional Chinese category folder layout under batch_dir
        cat_folder = batch_dir / cat_zh
        cat_folder.mkdir(parents=True, exist_ok=True)

        stem = f"{idx:02d}_{row['platform']}_{_slug(row['source_id'], 24)}_{_slug(row['title'], 32)}"
        dest_video = cat_folder / f"{stem}.mp4"

        # Prepare honest candidate.json conforming to candidate.template.json
        tags = [t for t in [cat_en.lower(), sub_en.lower(), row["platform"]] if t]
        cand_obj: dict[str, Any] = {
            "source_url": row["canonical_url"],
            "title": row["title"],
            "category": cat_en,
            "subcategory": sub_en,
            "creator": row.get("channel") or "",
            "series": "",
            "tags": tags,
            "screen": {
                "english": "unknown",
                "subtitles": "unknown",
                "watermark": "unknown",
                "content": "unknown",
                "visual_answerability": "unknown",
            },
            "observation_scope": "preview",
            "potential_targets": [],
            "diversity_review": {
                "compared_ids": [],
                "difference": "",
            },
        }
        cand_json_path = cand_dir / f"{stem}.candidate.json"
        cand_json_path.write_text(json.dumps(cand_obj, ensure_ascii=False, indent=2), encoding="utf-8")

        # Check against existing authoring catalog.sqlite
        chk = _run_catalog_check(cat_script, cat_db, cand_json_path)
        if chk.get("exact_duplicate"):
            skipped_dup += 1
            cand_json_path.unlink(missing_ok=True)
            db.update_candidate(row["id"], {"status": "prefilter_reject", "reject_reason": "CATALOG_SQLITE_EXACT_DUPLICATE"})
            continue

        if chk.get("compared_ids"):
            cand_obj["diversity_review"]["compared_ids"] = chk["compared_ids"]
            cand_json_path.write_text(json.dumps(cand_obj, ensure_ascii=False, indent=2), encoding="utf-8")

        # Copy or losslessly remux H.264 MP4 (preserving subtitles & aligning nonzero start_time to 0)
        codec = str(row.get("codec") or "")
        prefilter_info = {}
        try:
            prefilter_info = json.loads(row.get("prefilter_json") or "{}")
        except json.JSONDecodeError:
            prefilter_info = {}
        need_start_align = bool((prefilter_info.get("metrics") or {}).get("nonzero_start_time"))
        if transcode_h264:
            final_video, transcoded = _ensure_h264_mp4(
                src_video, dest_video, codec, sub_src=src_sub, align_start_zero=need_start_align
            )
        else:
            shutil.copy2(src_video, dest_video)
            final_video, transcoded = dest_video, False

        dest_sub = ""
        if src_sub and src_sub.is_file():
            ds = cat_folder / f"{stem}.en{src_sub.suffix.lower()}"
            shutil.copy2(src_sub, ds)
            dest_sub = str(ds)

        final_sha = sha256_file(final_video)

        item_entry = {
            "index": idx,
            "sourcing_db_id": row["id"],
            "platform": row["platform"],
            "source_id": row["source_id"],
            "source_url": row["canonical_url"],
            "title": row["title"],
            "channel": row.get("channel") or "",
            "category_en": cat_en,
            "category_zh": cat_zh,
            "subcategory_en": sub_en,
            "duration_sec": row.get("duration_sec"),
            "width": row.get("width"),
            "height": row.get("height"),
            "codec": "h264" if transcoded else codec,
            "transcoded_to_h264": transcoded,
            "wpm": row.get("wpm"),
            "screen_score": row.get("screen_score"),
            "prefilter_status": row["status"],
            "prefilter_warnings": json.loads(row.get("warnings_json") or "[]"),
            "visual_metrics": (prefilter_info.get("metrics") or {}).get("visual") or {},
            "video_path": str(final_video),
            "subtitle_path": dest_sub,
            "candidate_json_path": str(cand_json_path),
            "file_sha256": final_sha,
            "catalog_check_ran": chk.get("ran", False),
            "catalog_compared_ids": chk.get("compared_ids", []),
        }
        manifest_items.append(item_entry)

        receipt_path = cand_dir / f"{stem}.admission.json"
        safe_title = row["title"].replace('"', "'")
        commands_lines.extend([
            f"## [{idx:02d}] {cat_zh} / {sub_en} | {row['title']} ({row['platform']})",
            f"# 视频: {final_video}",
            f"# 1) 作者全片复看并补全 {cand_json_path} 的 screen=pass 与 10 条短考点后预占：",
            f'python3 "{cat_script}" --db "{cat_db}" reserve --candidate "{cand_json_path}" --video "{final_video}" --receipt "{receipt_path}"',
            f"# 2) 初始化出题任务：",
            f'python3 "{cat_script.parent.parent / "workflow_cli.py"}" init --video "{final_video}" --admission "{receipt_path}" --out jobs/auto_{idx:02d}_{_slug(row["source_id"], 16)} --title "{safe_title}" --category "{cat_en}" --subcategory "{sub_en}"',
            "",
        ])

        db.update_candidate(
            row["id"],
            {
                "status": "exported",
                "extra_json": json.dumps(
                    {
                        **(json.loads(row.get("extra_json") or "{}")),
                        "authoring_video_path": str(final_video),
                        "authoring_candidate_json": str(cand_json_path),
                        "authoring_batch": tag,
                    },
                    ensure_ascii=False,
                ),
            },
        )
        bridged += 1

    manifest = {
        "batch_name": tag,
        "created_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "batch_dir": str(batch_dir),
        "total_bridged": bridged,
        "skipped_catalog_duplicates": skipped_dup,
        "items": manifest_items,
    }
    manifest_path = batch_dir / "authoring_batch_manifest.json"
    manifest_path.write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
    (batch_dir / "00_批次说明与启动命令.txt").write_text("\n".join(commands_lines), encoding="utf-8")

    db.log_run(
        stage="bridge_to_authoring",
        inserted=bridged,
        dup_skipped=skipped_dup,
        notes=f"batch={tag}, dir={batch_dir}",
    )
    return {
        "batch_name": tag,
        "batch_dir": str(batch_dir),
        "manifest_path": str(manifest_path),
        "bridged": bridged,
        "skipped_catalog_duplicates": skipped_dup,
    }
