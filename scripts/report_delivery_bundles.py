#!/usr/bin/env python3
"""Audit and summarize delivery roll-up archives on Google Drive,
including per-archive & deduplicated bilingual video-category statistics,
cross-archive duplicate checks, and Feishu Card 2.0 table reporting.
"""
from __future__ import annotations

import argparse
from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import zipfile

sys.path.insert(0, str(Path(__file__).resolve().parent))
import pack_daily_delivery as pdd  # noqa: E402

CST = timezone(timedelta(hours=8))
PROJECT_ROOT = Path(os.environ.get("VQA_WORKFLOW_ROOT") or Path(__file__).resolve().parent.parent).resolve()
RECEIPTS_DIR = PROJECT_ROOT / "delivery_receipts"
TMP_AUDIT_DIR = PROJECT_ROOT / "daily_bundles" / ".tmp_bundle_audit"
DEFAULT_SUPPLIER = os.environ.get("VQA_SUPPLIER", "Supplier")


def norm_title(name: str) -> str:
    base = Path(name).name
    s = re.sub(r"\.(zip|7z|rar|mp4)$", "", base, flags=re.I)
    s = re.sub(r"_\d{4,8}$", "", s)
    if "_" in s:
        s = s.split("_", 1)[1]
    return re.sub(r"[^a-z0-9\u4e00-\u9fff]+", " ", s.lower()).strip()


def inspect_archive_entries(archive_name: str, local_path: Path | None) -> list[dict]:
    """Return list of inner package dicts: {name, rel_path, size, category_en, category_zh, category_bilingual}."""
    entries: list[dict] = []
    if local_path is None or not local_path.is_file():
        raise FileNotFoundError(f"Archive not available locally: {archive_name}")

    if archive_name.lower().endswith(".zip"):
        with zipfile.ZipFile(local_path, "r") as zf:
            for info in zf.infolist():
                if info.is_dir():
                    continue
                fname = Path(info.filename).name
                if fname.startswith("._") or "__MACOSX" in info.filename:
                    continue
                cat = pdd.classify_zip_name(fname)
                entries.append({
                    "name": fname,
                    "rel_path": info.filename,
                    "size": int(info.file_size or 0),
                    **cat,
                })
    elif archive_name.lower().endswith(".7z"):
        import py7zr  # type: ignore

        with py7zr.SevenZipFile(local_path, "r") as zf:
            for info in zf.list():
                if info.is_directory:
                    continue
                fname = Path(info.filename).name
                if fname.startswith("._") or "__MACOSX" in info.filename:
                    continue
                cat = pdd.classify_zip_name(fname)
                entries.append({
                    "name": fname,
                    "rel_path": info.filename,
                    "size": int(info.uncompressed or 0),
                    **cat,
                })
    else:
        raise ValueError(f"Unsupported archive format: {archive_name}")

    return entries


def build_report(
    remote_items: list[dict],
    local_dir: Path,
    *,
    supplier_prefix: str = DEFAULT_SUPPLIER,
    exclude_names: set[str] | None = None,
) -> dict:
    exclude = exclude_names or set()
    bundle_files = [
        it for it in remote_items
        if not it.get("IsDir")
        and (not supplier_prefix or str(it.get("Name") or "").startswith(supplier_prefix))
        and str(it.get("Name") or "") not in exclude
    ]
    bundle_files.sort(key=lambda x: x["Name"])

    bundles: list[dict] = []
    for it in bundle_files:
        name = it["Name"]
        local_p = local_dir / name
        entries = inspect_archive_entries(name, local_p if local_p.is_file() else None)
        zip_entries = [e for e in entries if e["name"].lower().endswith(".zip")]
        non_zip_entries = [e for e in entries if not e["name"].lower().endswith(".zip")]

        cat_counts = Counter(e["category_en"] for e in zip_entries)
        cat_summary = []
        for en, cnt in sorted(cat_counts.items(), key=lambda kv: (-kv[1], kv[0])):
            pair = pdd.EN_TO_PAIR.get(en.lower())
            zh = pair[1] if pair else en
            cat_summary.append({
                "category_en": en,
                "category_zh": zh,
                "category_bilingual": f"{zh} ({en})" if pair else en,
                "count": cnt,
            })

        in_names = Counter(e["name"] for e in zip_entries)
        in_dup_names = [k for k, v in in_names.items() if v > 1]
        in_titles = defaultdict(list)
        for e in zip_entries:
            in_titles[norm_title(e["name"])].append(e["name"])
        in_dup_titles = {k: v for k, v in in_titles.items() if len(v) > 1}

        bundles.append({
            "name": name,
            "drive_id": it.get("ID", ""),
            "drive_link": f"https://drive.google.com/open?id={it.get('ID', '')}" if it.get("ID") else "",
            "archive_size": int(it.get("Size") or 0),
            "archive_size_human": pdd._format_size(int(it.get("Size") or 0)),
            "mod_time_cst": (pdd._parse_mod_cst(str(it.get("ModTime") or "")) or datetime.now(CST)).strftime("%Y-%m-%d %H:%M:%S"),
            "zip_count": len(zip_entries),
            "non_zip_count": len(non_zip_entries),
            "non_zip_examples": [e["rel_path"] for e in non_zip_entries[:10]],
            "inner_uncompressed_bytes": sum(e["size"] for e in zip_entries),
            "category_summary": cat_summary,
            "internal_dup_names": in_dup_names,
            "internal_dup_titles": in_dup_titles,
            "entries": zip_entries,
        })

    by_exact: dict[str, list[tuple[str, dict]]] = defaultdict(list)
    by_title: dict[str, list[tuple[str, dict]]] = defaultdict(list)
    for b in bundles:
        for e in b["entries"]:
            by_exact[e["name"]].append((b["name"], e))
            by_title[norm_title(e["name"])].append((b["name"], e))

    cross_exact_dups = {
        k: [{"bundle": bn, "name": e["name"], "size": e["size"]} for bn, e in v]
        for k, v in by_exact.items()
        if len({bn for bn, _ in v}) > 1
    }
    cross_title_dups = {
        k: [{"bundle": bn, "name": e["name"], "size": e["size"]} for bn, e in v]
        for k, v in by_title.items()
        if len({bn for bn, _ in v}) > 1
    }

    # Detect older bundles whose titles are a strict subset of a newer bundle
    superseded_bundles: list[str] = []
    ordered_by_time = sorted(bundles, key=lambda b: (b["mod_time_cst"], b["name"]))
    title_sets = {b["name"]: {norm_title(e["name"]) for e in b["entries"]} for b in ordered_by_time}
    for i, b_old in enumerate(ordered_by_time):
        t_old = title_sets[b_old["name"]]
        if not t_old:
            continue
        for b_new in ordered_by_time[i + 1:]:
            if t_old.issubset(title_sets[b_new["name"]]):
                superseded_bundles.append(b_old["name"])
                break

    unique_by_title: dict[str, dict] = {}
    for b in ordered_by_time:
        for e in b["entries"]:
            nt = norm_title(e["name"])
            unique_by_title[nt] = {**e, "source_bundle": b["name"]}

    dedup_items = list(unique_by_title.values())
    dedup_total = len(dedup_items)
    dedup_cat_counts = Counter(e["category_en"] for e in dedup_items)
    dedup_cat_bytes = defaultdict(int)
    for e in dedup_items:
        dedup_cat_bytes[e["category_en"]] += e["size"]

    dedup_category_summary = []
    for en, cnt in sorted(dedup_cat_counts.items(), key=lambda kv: (-kv[1], kv[0])):
        pair = pdd.EN_TO_PAIR.get(en.lower())
        zh = pair[1] if pair else en
        dedup_category_summary.append({
            "category_en": en,
            "category_zh": zh,
            "category_bilingual": f"{zh} ({en})" if pair else en,
            "count": cnt,
            "ratio_pct": round(cnt / dedup_total * 100.0, 1) if dedup_total else 0.0,
            "total_bytes": dedup_cat_bytes[en],
            "total_size_human": pdd._format_size(dedup_cat_bytes[en]),
        })

    return {
        "generated_at": datetime.now(CST).strftime("%Y-%m-%d %H:%M:%S+08:00"),
        "supplier_prefix": supplier_prefix,
        "bundle_count": len(bundles),
        "raw_total_zips": sum(b["zip_count"] for b in bundles),
        "dedup_total_zips": dedup_total,
        "superseded_bundles": superseded_bundles,
        "cross_exact_dups_count": len(cross_exact_dups),
        "cross_title_dups_count": len(cross_title_dups),
        "cross_exact_dups": cross_exact_dups,
        "cross_title_dups": cross_title_dups,
        "dedup_category_summary": dedup_category_summary,
        "bundles": bundles,
    }


def build_feishu_card(report: dict, folder_link: str) -> dict:
    bundles = report["bundles"]
    superseded = set(report["superseded_bundles"])
    active_bundles = [b for b in bundles if b["name"] not in superseded]
    supplier_label = report.get("supplier_prefix") or "交付"

    t1_rows = []
    for b in bundles:
        top_cats = " / ".join(f"{c['category_zh']}:{c['count']}" for c in b["category_summary"][:4])
        if len(b["category_summary"]) > 4:
            top_cats += f" 等{len(b['category_summary'])}类"
        tag = "⚠️ 已被后续复交替代" if b["name"] in superseded else "✅ 有效交付"
        if b["internal_dup_names"] or b["internal_dup_titles"]:
            tag = "⚠️ 包内有重复"
        if b["non_zip_count"] > 0:
            tag += f"（含{b['non_zip_count']}非zip）"
        name_md = f"[{b['name']}]({b['drive_link']})" if b["drive_link"] else f"`{b['name']}`"
        t1_rows.append({
            "bundle": name_md,
            "count": f"{b['zip_count']} 条",
            "size": b["archive_size_human"],
            "status": tag,
            "cats": top_cats or "无",
        })

    col_defs = [
        {"name": "category", "display_name": "视频类型（中英对照）", "width": "auto", "data_type": "lark_md", "horizontal_align": "left"},
    ]
    bundle_col_keys: list[tuple[str, dict]] = []
    for idx, b in enumerate(active_bundles):
        ck = f"b_{idx}"
        bundle_col_keys.append((ck, b))
        col_defs.append({
            "name": ck,
            "display_name": b["name"],
            "width": "auto",
            "data_type": "lark_md",
            "horizontal_align": "right",
        })
    col_defs.extend([
        {"name": "dedup_total", "display_name": "去重合计", "width": "auto", "data_type": "lark_md", "horizontal_align": "right"},
        {"name": "ratio", "display_name": "占比", "width": "auto", "data_type": "lark_md", "horizontal_align": "right"},
    ])

    b_cat_lookup = {ck: {c["category_en"]: c["count"] for c in b["category_summary"]} for ck, b in bundle_col_keys}

    t2_rows = []
    for row in report["dedup_category_summary"]:
        en = row["category_en"]
        r_obj = {
            "category": row["category_bilingual"],
            "dedup_total": f"**{row['count']} 条**",
            "ratio": f"{row['ratio_pct']:.1f}%",
        }
        for ck, _ in bundle_col_keys:
            val = b_cat_lookup[ck].get(en, 0)
            r_obj[ck] = f"{val}" if val > 0 else "-"
        t2_rows.append(r_obj)

    total_row = {
        "category": "**合计 (Total)**",
        "dedup_total": f"**{report['dedup_total_zips']} 条**",
        "ratio": "**100.0%**",
    }
    for ck, b in bundle_col_keys:
        total_row[ck] = f"**{b['zip_count']}**"
    t2_rows.append(total_row)

    audit_lines = [
        "**🔍 跨包查重与结构核查结论**",
        f"- 共扫描 Google 云盘下 **`{report['bundle_count']}`** 个汇总大包。",
        f"- 原始累加共 **{report['raw_total_zips']}** 条，跨包按视频标题去重后**净累计交付 `{report['dedup_total_zips']}` 条**（覆盖 **{len(report['dedup_category_summary'])}** 个视频类型）。",
    ]
    if report["superseded_bundles"]:
        audit_lines.append(f"- ♻️ **替代包去重**：{', '.join(report['superseded_bundles'])} 已被更新批次覆盖，已自动去重。")
    if report["cross_title_dups"]:
        audit_lines.append(f"- ⚠️ **跨大包重复标题（共 {len(report['cross_title_dups'])} 组，去重合计已扣重）**")
    else:
        audit_lines.append("- ✅ **跨包去重验证**：各活跃汇总大包之间 **0 重复视频**。")

    internal_issues = [b["name"] for b in bundles if b["internal_dup_names"] or b["internal_dup_titles"]]
    if internal_issues:
        audit_lines.append(f"- ⚠️ 包内存在重复条目：{', '.join(internal_issues)}")
    else:
        audit_lines.append("- ✅ **单包内部查重**：所有汇总大包内部均 **0 重复条目**。")

    header_md = [
        f"**统计时间**：{report['generated_at']}",
        f"**有效累计交付（去重后）**：共 **{report['dedup_total_zips']} 条**（{len(report['dedup_category_summary'])} 个视频类型）",
    ]
    if folder_link:
        header_md.append(f"**云盘目录**：[打开交付目录]({folder_link})")

    return {
        "schema": "2.0",
        "config": {"wide_screen_mode": True},
        "header": {
            "title": {
                "tag": "plain_text",
                "content": f"📊 Google 云盘「{supplier_label}」汇总交付包全量分类统计报告",
            },
            "subtitle": {
                "tag": "plain_text",
                "content": f"共 {report['bundle_count']} 个汇总大包 · 去重净累计 {report['dedup_total_zips']} 条",
            },
            "template": "blue",
        },
        "body": {
            "elements": [
                {"tag": "markdown", "content": "\n".join(header_md)},
                {"tag": "hr"},
                {"tag": "markdown", "content": f"**📦 一、各「{supplier_label}」汇总大包总览**"},
                {
                    "tag": "table",
                    "page_size": max(10, len(t1_rows)),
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
                        {"name": "bundle", "display_name": "汇总大包", "width": "auto", "data_type": "lark_md", "horizontal_align": "left"},
                        {"name": "count", "display_name": "内含条数", "width": "auto", "data_type": "lark_md", "horizontal_align": "right"},
                        {"name": "size", "display_name": "体积", "width": "auto", "data_type": "lark_md", "horizontal_align": "right"},
                        {"name": "status", "display_name": "核查状态", "width": "auto", "data_type": "lark_md", "horizontal_align": "left"},
                        {"name": "cats", "display_name": "主要类型分布", "width": "auto", "data_type": "lark_md", "horizontal_align": "left"},
                    ],
                    "rows": t1_rows,
                },
                {"tag": "hr"},
                {"tag": "markdown", "content": "**📊 二、累计视频类型统计（中英对照，已去重）**"},
                {
                    "tag": "table",
                    "page_size": max(12, len(t2_rows)),
                    "row_height": "low",
                    "header_style": {
                        "text_align": "left",
                        "text_size": "normal",
                        "background_style": "grey",
                        "text_color": "default",
                        "bold": True,
                        "lines": 1,
                    },
                    "columns": col_defs,
                    "rows": t2_rows,
                },
                {"tag": "hr"},
                {"tag": "markdown", "content": "\n".join(audit_lines)},
            ]
        },
    }


def build_fallback_text(report: dict, folder_link: str) -> str:
    supplier_label = report.get("supplier_prefix") or "交付"
    lines = [
        f"📊 Google 云盘「{supplier_label}」汇总交付包全量分类统计报告",
        f"• 统计时间：{report['generated_at']}",
        f"• 汇总大包数：{report['bundle_count']} 个 | 去重净累计：{report['dedup_total_zips']} 条",
    ]
    if folder_link:
        lines.append(f"• 云盘目录：{folder_link}")
    lines.append("")
    lines.append("【各大包明细】")
    for b in report["bundles"]:
        lines.append(f"• {b['name']}：{b['zip_count']} 条（{b['archive_size_human']}）")
    lines.append("")
    lines.append("【去重后视频类型统计（中英对照）】")
    for r in report["dedup_category_summary"]:
        lines.append(f"• {r['category_bilingual']}：{r['count']} 条（{r['ratio_pct']:.1f}%）")
    lines.append(f"• 合计 (Total)：{report['dedup_total_zips']} 条（100.0%）")
    return "\n".join(lines)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--remote", default=f"gdrive:{os.environ.get('GDRIVE_DIR', 'VQA交付')}")
    parser.add_argument("--supplier", default=DEFAULT_SUPPLIER, help="Filename prefix filter for roll-up archives")
    parser.add_argument("--local-dir", type=Path, default=TMP_AUDIT_DIR)
    parser.add_argument("--exclude-bundle", action="append", default=[], help="Bundle filename(s) to exclude")
    parser.add_argument("--folder-link", default=os.environ.get("GDRIVE_FOLDER_LINK", ""))
    parser.add_argument("--save-json", type=Path, default=RECEIPTS_DIR / "delivery_bundles_summary.json")
    parser.add_argument("--send-feishu", action="store_true")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--chat-id", default=None)
    args = parser.parse_args()

    remote_items = pdd._rclone_lsjson(args.remote)
    report = build_report(
        remote_items,
        args.local_dir,
        supplier_prefix=args.supplier,
        exclude_names=set(args.exclude_bundle),
    )
    args.save_json.parent.mkdir(parents=True, exist_ok=True)
    args.save_json.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")

    summary_out = {k: v for k, v in report.items() if k != "bundles"}
    summary_out["bundles"] = [{k: v for k, v in b.items() if k != "entries"} for b in report["bundles"]]
    print(json.dumps(summary_out, ensure_ascii=False, indent=2))

    if args.send_feishu or args.dry_run:
        card = build_feishu_card(report, folder_link=args.folder_link)
        fallback = build_fallback_text(report, folder_link=args.folder_link)
        with tempfile.NamedTemporaryFile("w", suffix=".json", encoding="utf-8", delete=False) as tf:
            json.dump(card, tf, ensure_ascii=False, indent=2)
            card_path = Path(tf.name)
        try:
            cmd = [
                pdd.PYTHON_BIN,
                str(pdd.NOTIFY_SCRIPT),
                "--card-file",
                str(card_path),
                "--fallback-text",
                fallback,
            ]
            if args.chat_id:
                cmd.extend(["--chat-id", args.chat_id])
            if args.dry_run and not args.send_feishu:
                cmd.append("--dry-run")
            subprocess.run(cmd, cwd=str(PROJECT_ROOT), check=True)
        finally:
            card_path.unlink(missing_ok=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
