#!/usr/bin/env python3
"""Daily VQA delivery roll-up packager & Feishu video-category reporter.

Packages individual VQA delivery ZIPs in `gdrive:VQA交付` matching the target
date into `<VQA_ROOT>/daily_bundles/<SUPPLIER>_VQA交付_<MMDD>.zip`
(ZIP_STORED), records a manifest with per-category counts under
`<VQA_ROOT>/delivery_receipts/`, and optionally uploads the daily
bundle to `gdrive:VQA交付` + sends a Feishu interactive table report (bilingual
category breakdown + Google Drive links).
"""
from __future__ import annotations

import argparse
from collections import defaultdict
from datetime import datetime, timezone, timedelta
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import time
import zipfile

PROJECT_ROOT = Path(os.environ.get("VQA_WORKFLOW_ROOT") or Path(__file__).resolve().parent.parent).resolve()
DEFAULT_SUPPLIER = os.environ.get("VQA_SUPPLIER", "Supplier")
DELIVERIES_DIR = PROJECT_ROOT / "deliveries"
DAILY_BUNDLES_DIR = PROJECT_ROOT / "daily_bundles"
RECEIPTS_DIR = PROJECT_ROOT / "delivery_receipts"
UPLOAD_SCRIPT = PROJECT_ROOT / "scripts" / "upload_delivery_gdrive.sh"
NOTIFY_SCRIPT = PROJECT_ROOT / "scripts" / "notify_feishu.py"
TAXONOMY_PATH = (
    PROJECT_ROOT
    / "videoqa-case-delivery"
    / "runtime"
    / "pi-1.6.12"
    / "references"
    / "video-taxonomy.json"
)
PYTHON_BIN = (
    str(PROJECT_ROOT / ".venv" / "bin" / "python")
    if (PROJECT_ROOT / ".venv" / "bin" / "python").is_file()
    else sys.executable
)
RCLONE_BIN = os.environ.get("RCLONE_BIN", str(Path.home() / ".local" / "bin" / "rclone"))
CST = timezone(timedelta(hours=8))

DEFAULT_CATEGORY_ZH: dict[str, str] = {
    "Daily Life": "日常生活",
    "Tech & Science": "科技与科学",
    "Music": "音乐",
    "Sports": "体育",
    "Film & TV": "影视",
    "Culture & Politics": "文化与政治",
    "Performance": "表演",
    "Games": "游戏",
}


def _log(msg: str) -> None:
    ts = datetime.now(CST).strftime("%Y-%m-%d %H:%M:%S")
    print(f"[{ts}] {msg}", file=sys.stderr, flush=True)


def _rclone_bin() -> str:
    return RCLONE_BIN if Path(RCLONE_BIN).is_file() else "rclone"


def _rclone_lsjson(remote: str) -> list[dict]:
    proc = subprocess.run([_rclone_bin(), "lsjson", remote], capture_output=True, text=True, check=True)
    return json.loads(proc.stdout or "[]")


def _rclone_link(target: str) -> str:
    proc = subprocess.run([_rclone_bin(), "link", target], capture_output=True, text=True)
    if proc.returncode != 0:
        return ""
    lines = [ln.strip() for ln in (proc.stdout or "").splitlines() if ln.strip()]
    return lines[-1] if lines else ""


def _parse_mod_cst(mod_time: str) -> datetime | None:
    if not mod_time:
        return None
    s = mod_time.replace("Z", "+00:00")
    try:
        return datetime.fromisoformat(s).astimezone(CST)
    except ValueError:
        return None


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(4 * 1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def _format_size(num_bytes: int) -> str:
    if num_bytes >= 1024 ** 3:
        return f"{num_bytes / (1024 ** 3):.2f} GiB"
    return f"{num_bytes / (1024 ** 2):.1f} MiB"


def _load_taxonomy_maps() -> tuple[dict[str, tuple[str, str]], dict[str, tuple[str, str]]]:
    en_to_pair: dict[str, tuple[str, str]] = {}
    zh_to_pair: dict[str, tuple[str, str]] = {}

    pairs: list[tuple[str, str]] = list(DEFAULT_CATEGORY_ZH.items())
    if TAXONOMY_PATH.is_file():
        try:
            raw = json.loads(TAXONOMY_PATH.read_text(encoding="utf-8"))
            if isinstance(raw, list):
                for entry in raw:
                    en = str(entry.get("value") or "").strip()
                    zh = str(entry.get("label") or "").strip()
                    if en and zh:
                        pairs.append((en, zh))
        except Exception:
            pass

    for en, zh in pairs:
        en_to_pair[en.lower()] = (en, zh)
        zh_to_pair[zh] = (en, zh)
    return en_to_pair, zh_to_pair


EN_TO_PAIR, ZH_TO_PAIR = _load_taxonomy_maps()


def classify_zip_name(name: str) -> dict[str, str]:
    raw_prefix = name.split("_", 1)[0].strip() if "_" in name else ""
    if not raw_prefix:
        return {
            "category_raw": "",
            "category_en": "Uncategorized",
            "category_zh": "未分类",
            "category_bilingual": "未分类 (Uncategorized)",
        }

    pair = EN_TO_PAIR.get(raw_prefix.lower()) or ZH_TO_PAIR.get(raw_prefix)
    if pair:
        en, zh = pair
        return {
            "category_raw": raw_prefix,
            "category_en": en,
            "category_zh": zh,
            "category_bilingual": f"{zh} ({en})",
        }

    return {
        "category_raw": raw_prefix,
        "category_en": raw_prefix,
        "category_zh": raw_prefix,
        "category_bilingual": f"{raw_prefix} (未映射类型)",
    }


def summarize_by_category(items: list[dict]) -> list[dict]:
    total_count = len(items)
    grouped: dict[str, dict] = defaultdict(lambda: {"count": 0, "total_bytes": 0, "meta": None})
    for it in items:
        cat = {
            "category_en": it.get("category_en") or "Uncategorized",
            "category_zh": it.get("category_zh") or "未分类",
            "category_bilingual": it.get("category_bilingual") or "未分类 (Uncategorized)",
        }
        key = cat["category_en"]
        grouped[key]["count"] += 1
        grouped[key]["total_bytes"] += int(it.get("remote_size") or 0)
        grouped[key]["meta"] = cat

    rows: list[dict] = []
    for key, val in grouped.items():
        meta = val["meta"]
        cnt = val["count"]
        ratio = (cnt / total_count * 100.0) if total_count > 0 else 0.0
        rows.append({
            "category_en": meta["category_en"],
            "category_zh": meta["category_zh"],
            "category_bilingual": meta["category_bilingual"],
            "count": cnt,
            "ratio_pct": round(ratio, 1),
            "total_bytes": val["total_bytes"],
            "total_size_human": _format_size(val["total_bytes"]),
        })

    rows.sort(key=lambda r: (-r["count"], r["category_en"]))
    return rows


def collect_daily_zips(
    date_yyyymmdd: str,
    remote: str = "gdrive:VQA交付",
    match_mode: str = "suffix",
) -> tuple[list[dict], list[dict]]:
    mmdd = date_yyyymmdd[4:8]
    target_date = f"{date_yyyymmdd[:4]}-{date_yyyymmdd[4:6]}-{date_yyyymmdd[6:8]}"
    remote_items = _rclone_lsjson(remote)

    matched: list[dict] = []
    excluded_today: list[dict] = []

    for item in remote_items:
        if item.get("IsDir"):
            continue
        name = str(item.get("Name") or "")
        if not name.endswith(".zip"):
            continue
        # Exclude daily roll-up archives themselves
        if re.match(rf"^{re.escape(DEFAULT_SUPPLIER)}_VQA交付_\d{{4,8}}\.zip$", name):
            continue

        dt_cst = _parse_mod_cst(str(item.get("ModTime") or ""))
        mod_date = dt_cst.strftime("%Y-%m-%d") if dt_cst else ""
        remote_size = int(item.get("Size") or 0)
        suffix_match = name.endswith(f"_{mmdd}.zip")
        mod_match = mod_date == target_date

        is_included = suffix_match if match_mode == "suffix" else (suffix_match or mod_match)
        cat_info = classify_zip_name(name)
        local_path = DELIVERIES_DIR / name
        local_matches = local_path.is_file() and local_path.stat().st_size == remote_size

        record = {
            "name": name,
            "remote_id": item.get("ID", ""),
            "remote_size": remote_size,
            "mod_time_cst": dt_cst.strftime("%Y-%m-%d %H:%M:%S") if dt_cst else "",
            "local_path": str(local_path) if local_matches else "",
            "local_exists": local_matches,
            **cat_info,
        }

        if is_included:
            matched.append(record)
        elif mod_match:
            excluded_today.append(record)

    matched.sort(key=lambda x: x["name"])
    excluded_today.sort(key=lambda x: x["name"])
    return matched, excluded_today


def build_daily_bundle(
    date_yyyymmdd: str,
    remote: str = "gdrive:VQA交付",
    match_mode: str = "suffix",
    dry_run: bool = False,
) -> dict:
    t0 = time.monotonic()
    mmdd = date_yyyymmdd[4:8]
    _log(f"Scanning {remote} for date={date_yyyymmdd} (match_mode={match_mode})...")
    items, excluded_today = collect_daily_zips(date_yyyymmdd, remote=remote, match_mode=match_mode)
    cat_summary = summarize_by_category(items)
    total_items_bytes = sum(int(it.get("remote_size") or 0) for it in items)

    DAILY_BUNDLES_DIR.mkdir(parents=True, exist_ok=True)
    RECEIPTS_DIR.mkdir(parents=True, exist_ok=True)

    bundle_name = f"{DEFAULT_SUPPLIER}_VQA交付_{mmdd}.zip"
    bundle_path = DAILY_BUNDLES_DIR / bundle_name
    manifest_path = RECEIPTS_DIR / f"daily_{date_yyyymmdd}_manifest.json"

    result = {
        "date": f"{date_yyyymmdd[:4]}-{date_yyyymmdd[4:6]}-{date_yyyymmdd[6:8]}",
        "mmdd": mmdd,
        "remote": remote,
        "match_mode": match_mode,
        "bundle_name": bundle_name,
        "bundle_path": str(bundle_path),
        "count": len(items),
        "total_items_bytes": total_items_bytes,
        "total_items_size_human": _format_size(total_items_bytes),
        "category_summary": cat_summary,
        "excluded_today_count": len(excluded_today),
        "excluded_today": excluded_today,
        "items": items,
        "dry_run": dry_run,
    }

    _log(
        f"Matched {len(items)} ZIP(s) ({_format_size(total_items_bytes)}), "
        f"categories={len(cat_summary)}, excluded_today={len(excluded_today)} "
        f"in {time.monotonic() - t0:.1f}s."
    )

    if dry_run or not items:
        return result

    tmp_dir = DAILY_BUNDLES_DIR / f".tmp_{date_yyyymmdd}_{os.getpid()}"
    tmp_bundle = DAILY_BUNDLES_DIR / f".{bundle_name}.tmp.{os.getpid()}"
    rclone = _rclone_bin()

    try:
        local_sources: list[tuple[str, Path]] = []
        remote_downloads = 0
        for it in items:
            if it["local_exists"]:
                local_sources.append((it["name"], Path(it["local_path"])))
            else:
                tmp_dir.mkdir(parents=True, exist_ok=True)
                remote_downloads += 1
                _log(f"Downloading remote-only/updated ZIP ({remote_downloads}): {it['name']}")
                subprocess.run([rclone, "copy", f"{remote}/{it['name']}", str(tmp_dir)], check=True)
                local_sources.append((it["name"], tmp_dir / it["name"]))

        t_zip = time.monotonic()
        _log(f"Packaging {len(local_sources)} ZIP(s) into {bundle_name} (ZIP_STORED)...")
        with zipfile.ZipFile(tmp_bundle, "w", compression=zipfile.ZIP_STORED, allowZip64=True) as zout:
            for idx, (name, src) in enumerate(local_sources, 1):
                zout.write(src, arcname=name)
                if idx % 10 == 0 or idx == len(local_sources):
                    _log(f"  packed {idx}/{len(local_sources)} ({name})")
        os.replace(tmp_bundle, bundle_path)
        zip_sec = time.monotonic() - t_zip
        _log(f"Created {bundle_name} ({_format_size(bundle_path.stat().st_size)}) in {zip_sec:.1f}s.")

        t_hash = time.monotonic()
        bundle_sha = _sha256(bundle_path)
        _log(f"Computed SHA-256 ({bundle_sha[:16]}...) in {time.monotonic() - t_hash:.1f}s.")

        result["bundle_size"] = bundle_path.stat().st_size
        result["bundle_size_human"] = _format_size(result["bundle_size"])
        result["bundle_sha256"] = bundle_sha
        result["created_at"] = datetime.now(CST).strftime("%Y-%m-%d %H:%M:%S+08:00")
        result["pack_elapsed_sec"] = round(time.monotonic() - t0, 1)
        manifest_path.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
        result["manifest_path"] = str(manifest_path)
    finally:
        if tmp_bundle.exists():
            tmp_bundle.unlink(missing_ok=True)
        if tmp_dir.exists():
            shutil.rmtree(tmp_dir, ignore_errors=True)

    return result


def build_feishu_card(
    info: dict,
    *,
    bundle_link: str = "",
    folder_link: str = "",
    upload_elapsed_sec: float | None = None,
) -> dict:
    date_str = info["date"]
    bundle_name = info["bundle_name"]
    count = info["count"]
    size_human = info.get("bundle_size_human") or info.get("total_items_size_human") or "0 MiB"
    cat_summary: list[dict] = info.get("category_summary") or []
    excluded_today: list[dict] = info.get("excluded_today") or []
    created_at = info.get("created_at") or datetime.now(CST).strftime("%Y-%m-%d %H:%M:%S+08:00")

    summary_lines = [
        f"**打包时间**：{created_at}",
        f"**汇总大包**：`{bundle_name}`（{size_human}）",
        f"**交付统计**：共 **{count} 条**（覆盖 **{len(cat_summary)}** 个视频类型）",
    ]
    if info.get("bundle_sha256"):
        summary_lines.append(f"**校验 SHA-256**：`{info['bundle_sha256'][:16]}...`")
    if upload_elapsed_sec is not None:
        pack_sec = info.get("pack_elapsed_sec")
        if pack_sec is not None:
            summary_lines.append(f"**执行耗时**：打包 {pack_sec:.0f}s · 上传 {upload_elapsed_sec:.0f}s")
        else:
            summary_lines.append(f"**上传耗时**：{upload_elapsed_sec:.0f}s")
    if bundle_link:
        summary_lines.append(f"**云盘大包直链**：[打开 {bundle_name}]({bundle_link})")
    if folder_link:
        summary_lines.append(f"**云盘目录**：[打开 VQA交付 目录]({folder_link})")

    table_rows = []
    for row in cat_summary:
        table_rows.append({
            "category": row["category_bilingual"],
            "count": f"{row['count']} 条",
            "ratio": f"{row['ratio_pct']:.1f}%",
            "size": row["total_size_human"],
        })
    table_rows.append({
        "category": "**合计 (Total)**",
        "count": f"**{count} 条**",
        "ratio": "**100.0%**" if count > 0 else "**0.0%**",
        "size": f"**{info.get('total_items_size_human') or size_human}**",
    })

    elements: list[dict] = [
        {"tag": "markdown", "content": "\n".join(summary_lines)},
        {"tag": "hr"},
        {"tag": "markdown", "content": "**📊 视频类型盘点明细（中英对照）**"},
        {
            "tag": "table",
            "page_size": max(10, len(table_rows)),
            "row_height": "low",
            "header_style": {
                "text_align": "left",
                "text_size": "normal",
                "background_style": "grey",
                "text_color": "default",
                "bold": True,
                "lines": 1,
            },
            "columns": [
                {
                    "name": "category",
                    "display_name": "视频类型（中英对照）",
                    "width": "auto",
                    "data_type": "lark_md",
                    "horizontal_align": "left",
                },
                {
                    "name": "count",
                    "display_name": "数量（条）",
                    "width": "auto",
                    "data_type": "lark_md",
                    "horizontal_align": "right",
                },
                {
                    "name": "ratio",
                    "display_name": "占比",
                    "width": "auto",
                    "data_type": "lark_md",
                    "horizontal_align": "right",
                },
                {
                    "name": "size",
                    "display_name": "体积",
                    "width": "auto",
                    "data_type": "lark_md",
                    "horizontal_align": "right",
                },
            ],
            "rows": table_rows,
        },
    ]

    if excluded_today:
        ex_lines = [
            f"ℹ️ **预留未打入**（今日修改但非 `_{info['mmdd']}.zip` 后缀，共 {len(excluded_today)} 条，待排查）："
        ]
        for ex in excluded_today[:10]:
            ex_lines.append(f"- `{ex['name']}`")
        if len(excluded_today) > 10:
            ex_lines.append(f"- ... 其余 {len(excluded_today) - 10} 条见 manifest")
        elements.append({"tag": "hr"})
        elements.append({"tag": "markdown", "content": "\n".join(ex_lines)})

    return {
        "schema": "2.0",
        "config": {"wide_screen_mode": True},
        "header": {
            "title": {
                "tag": "plain_text",
                "content": f"📦 每日 VQA 交付汇总与视频类型报告（{date_str}）",
            },
            "subtitle": {
                "tag": "plain_text",
                "content": f"{bundle_name} · 共 {count} 条 · {size_human}",
            },
            "template": "blue" if count > 0 else "orange",
        },
        "body": {"elements": elements},
    }


def build_feishu_fallback_text(
    info: dict,
    *,
    bundle_link: str = "",
    folder_link: str = "",
) -> str:
    size_human = info.get("bundle_size_human") or info.get("total_items_size_human") or "0 MiB"
    lines = [
        f"📦 {info['date']} 每日 VQA 交付汇总与视频类型报告",
        f"• 汇总大包：{info['bundle_name']}（{size_human}）",
        f"• 今日累计交付：{info['count']} 条",
    ]
    if bundle_link:
        lines.append(f"• 云盘大包链接：{bundle_link}")
    if folder_link:
        lines.append(f"• 云盘目录（VQA交付）：{folder_link}")
    lines.append("")
    lines.append("【视频类型盘点（中英对照）】")
    for row in info.get("category_summary") or []:
        lines.append(
            f"• {row['category_bilingual']}：{row['count']} 条（{row['ratio_pct']:.1f}%，{row['total_size_human']}）"
        )
    lines.append(f"• 合计 (Total)：{info['count']} 条（100.0%，{info.get('total_items_size_human') or size_human}）")

    excluded_today = info.get("excluded_today") or []
    if excluded_today:
        lines.append("")
        lines.append(f"ℹ️ 预留未打入（非 _{info['mmdd']}.zip 后缀，共 {len(excluded_today)} 条）：")
        for ex in excluded_today[:10]:
            lines.append(f"  - {ex['name']}")
    return "\n".join(lines)


def send_feishu_report(
    info: dict,
    *,
    bundle_link: str = "",
    folder_link: str = "",
    upload_elapsed_sec: float | None = None,
    chat_id: str | None = None,
    dry_run: bool = False,
) -> None:
    card = build_feishu_card(
        info,
        bundle_link=bundle_link,
        folder_link=folder_link,
        upload_elapsed_sec=upload_elapsed_sec,
    )
    fallback_text = build_feishu_fallback_text(
        info,
        bundle_link=bundle_link,
        folder_link=folder_link,
    )

    with tempfile.NamedTemporaryFile("w", suffix=".json", encoding="utf-8", delete=False) as tf:
        json.dump(card, tf, ensure_ascii=False, indent=2)
        card_file = Path(tf.name)

    try:
        cmd = [
            PYTHON_BIN,
            str(NOTIFY_SCRIPT),
            "--card-file",
            str(card_file),
            "--fallback-text",
            fallback_text,
        ]
        if chat_id:
            cmd.extend(["--chat-id", chat_id])
        if dry_run:
            cmd.append("--dry-run")
        subprocess.run(cmd, cwd=str(PROJECT_ROOT), check=True)
    finally:
        card_file.unlink(missing_ok=True)


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Package daily VQA delivery roll-up ZIP and optionally upload to Google Drive + send Feishu bilingual table report."
    )
    parser.add_argument(
        "--date",
        default=datetime.now(CST).strftime("%Y%m%d"),
        help="Target date YYYYMMDD (default: today CST)",
    )
    parser.add_argument(
        "--remote",
        default="gdrive:VQA交付",
        help="rclone remote folder (default: gdrive:VQA交付)",
    )
    parser.add_argument(
        "--match-mode",
        choices=("suffix", "union"),
        default="suffix",
        help="Matching mode: 'suffix' matches only _<MMDD>.zip (default); 'union' also matches files modified on target date.",
    )
    parser.add_argument(
        "--upload",
        action="store_true",
        help="Upload daily roll-up ZIP to gdrive:VQA交付 and send Feishu bilingual table report",
    )
    parser.add_argument(
        "--no-feishu",
        action="store_true",
        help="When --upload is set, skip Feishu notification",
    )
    parser.add_argument(
        "--chat-id",
        default=None,
        help="Override Feishu target chat_id (default: FEISHU_DELIVERY_CHAT_ID)",
    )
    parser.add_argument(
        "--preview-card",
        action="store_true",
        help="With --dry-run, also preview the Feishu interactive card JSON & fallback text",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Preview matched daily packages & category report without creating ZIP or uploading",
    )
    args = parser.parse_args()

    if not re.fullmatch(r"\d{8}", args.date):
        parser.error("--date must be YYYYMMDD")

    info = build_daily_bundle(
        args.date,
        remote=args.remote,
        match_mode=args.match_mode,
        dry_run=args.dry_run,
    )
    print(json.dumps(info, ensure_ascii=False, indent=2))

    if args.dry_run:
        if args.preview_card:
            send_feishu_report(
                info,
                bundle_link="https://drive.google.com/open?id=<dry-run-bundle>",
                folder_link="https://drive.google.com/open?id=<dry-run-folder>",
                chat_id=args.chat_id,
                dry_run=True,
            )
        return 0

    if info["count"] == 0:
        _log(f"No delivered ZIPs matched for {info['date']} (mode={args.match_mode}) in {args.remote}.")
        if args.upload and not args.no_feishu:
            folder_link = _rclone_link(args.remote)
            send_feishu_report(info, folder_link=folder_link, chat_id=args.chat_id, dry_run=False)
        return 0

    if args.upload:
        t_up = time.monotonic()
        _log(f"Uploading {info['bundle_name']} to {args.remote} via {UPLOAD_SCRIPT.name}...")
        upload_cmd = ["bash", str(UPLOAD_SCRIPT), "--no-notify-feishu", info["bundle_path"]]
        subprocess.run(upload_cmd, cwd=str(PROJECT_ROOT), check=True)
        upload_sec = time.monotonic() - t_up
        _log(f"Uploaded {info['bundle_name']} in {upload_sec:.1f}s.")

        folder_link = _rclone_link(args.remote)
        bundle_link = _rclone_link(f"{args.remote}/{info['bundle_name']}")
        info["bundle_link"] = bundle_link
        info["folder_link"] = folder_link
        info["upload_elapsed_sec"] = round(upload_sec, 1)

        if info.get("manifest_path"):
            Path(info["manifest_path"]).write_text(
                json.dumps(info, ensure_ascii=False, indent=2),
                encoding="utf-8",
            )

        if not args.no_feishu:
            _log("Sending Feishu bilingual category table report...")
            send_feishu_report(
                info,
                bundle_link=bundle_link,
                folder_link=folder_link,
                upload_elapsed_sec=upload_sec,
                chat_id=args.chat_id,
                dry_run=False,
            )

    _log("All done.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
