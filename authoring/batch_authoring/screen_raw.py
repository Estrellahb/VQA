"""Extract, hash, ffprobe-screen, and deduplicate raw video batch archives against local catalog snapshots."""
from __future__ import annotations

import argparse
from collections import Counter, defaultdict
import csv
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import sqlite3
import subprocess
from urllib.parse import parse_qs, urlsplit
from zipfile import ZipFile

ROOT = Path(os.environ.get("VQA_ROOT", str(Path(__file__).resolve().parents[2])))
OUTPUT = Path(os.environ.get("BATCH_OUTPUT_DIR", str(ROOT / "results_for_review")))
WORK_VIDEOS = Path(os.environ.get("WORK_VIDEOS_DIR", str(ROOT / "authoring" / "work_videos")))
ARCHIVE_DIR = Path(os.environ.get("RAW_ARCHIVE_DIR", str(ROOT / "raw_video")))
DEFAULT_BATCHES = {"music_batch": "Music", "film_batch": "Film & TV", "culture_batch": "Culture & Politics"}
MEDIA = {".mp4", ".mkv", ".webm", ".mov", ".m4v", ".avi", ".ts", ".wmv", ".mpg", ".mpeg"}
UUID = r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}"
NPS_ID = rf"(?:{UUID}|[0-9a-f]{{8}}(?:-[0-9a-f]{{4}}){{2}}-[0-9a-f]{{16}})"
WORKFLOW = ROOT / "authoring" / "VideoQA_同事交接_20261127" / "workflow"
CATALOGS = [WORKFLOW / "shared" / "catalog.sqlite"]


def source_from_name(path: Path) -> tuple[str, str]:
    stem = path.stem
    match = re.search(r"(?:^|\[)youtube[_-]([\w-]{11})(?=$|[\] _])", stem, re.ASCII)
    if match:
        return "youtube:" + match[1], "https://www.youtube.com/watch?v=" + match[1]
    for namespace, host in [("nps", "https://www.nps.gov/media/video/view.htm?id="), ("peertube", "")]:
        pattern = NPS_ID if namespace == "nps" else UUID
        match = re.search(rf"(?:^|\[){namespace}_({pattern})(?=$|[\] _])", stem, re.I)
        if match:
            return namespace + ":" + match[1].lower(), host + match[1] if host else ""
    for namespace, url in [
        ("pbs", "https://player.pbs.org/viralplayer/{}/"),
        ("wikimedia", "https://commons.wikimedia.org/?curid={}"),
        ("tedtalk", ""),
    ]:
        match = re.search(rf"(?:^|\[){namespace}_(\d+)(?=$|[\] _])", stem, re.I)
        if match:
            return namespace + ":" + match[1], url.format(match[1])
    match = re.search(r"\[archiveorg_([^\]]+)\]", stem)
    if match:
        return "archiveorg-item:" + match[1], "https://archive.org/details/" + match[1]
    for namespace in ("archiveorg", "html5mediaembed", "nps", "peertube", "vimeo", "wikimedia", "nasa", "loc", "dvids"):
        match = re.search(rf"(?:^|\[){namespace}_([^\]]+)", stem, re.I)
        if match:
            return namespace + "-filename:" + match[1].casefold(), ""
    return "", ""


def source_from_catalog(row: dict) -> str:
    key = row.get("source_key") or ""
    url = urlsplit(row.get("source_url") or key.removeprefix("url:"))
    if key.startswith("youtube:"):
        return key
    if url.hostname in {"archive.org", "www.archive.org"}:
        parts = url.path.strip("/").split("/")
        if len(parts) == 2 and parts[0] == "details":
            return "archiveorg-item:" + parts[1]
    if url.hostname in {"nps.gov", "www.nps.gov"}:
        identifier = parse_qs(url.query.lower()).get("id", [""])[0]
        if re.fullmatch(NPS_ID, identifier):
            return "nps:" + identifier
    if url.hostname and url.hostname.endswith(".pbs.org"):
        match = re.search(r"\b(\d{8,})/?$", url.path)
        if match:
            return "pbs:" + match[1]
    if url.hostname == "commons.wikimedia.org":
        identifier = parse_qs(url.query).get("curid", [""])[0]
        if identifier.isdecimal():
            return "wikimedia:" + identifier
    if re.search(r"/videos/(?:watch/|embed/)?" + UUID + "/?$", url.path, re.I):
        return "peertube:" + url.path.rstrip("/").split("/")[-1].lower()
    return key


def atomic_text(path: Path, write) -> None:
    temp = path.with_name(path.name + ".tmp")
    try:
        with temp.open("w", encoding="utf-8-sig" if path.suffix == ".csv" else "utf-8", newline="") as stream:
            write(stream)
        os.replace(temp, path)
    finally:
        temp.unlink(missing_ok=True)


def probe(path: Path) -> dict:
    fields = "format=duration,format_name:stream=codec_type,codec_name,width,height:stream_tags=language,title:stream_disposition=attached_pic"
    run = subprocess.run(["ffprobe", "-v", "error", "-show_entries", fields, "-of", "json", str(path)], capture_output=True, timeout=45)
    if run.returncode:
        raise ValueError(run.stderr.decode("utf-8", "replace").strip()[:450])
    data = json.loads(run.stdout)
    streams = data.get("streams", [])
    video = next((s for s in streams if s["codec_type"] == "video" and not s.get("disposition", {}).get("attached_pic")), None)
    duration = float(data.get("format", {}).get("duration", 0))
    width, height = (video["width"], video["height"]) if video else (0, 0)
    flags = []
    if not video:
        flags.append("NO_VIDEO")
    if not 300 <= duration <= 900:
        flags.append("DURATION_OUTSIDE_300_900")
    if min(width, height) < 720:
        flags.append("SHORT_EDGE_BELOW_720")
    return {
        "duration_sec": duration,
        "width": width,
        "height": height,
        "codec": video["codec_name"] if video else "",
        "audio": [s for s in streams if s["codec_type"] == "audio"],
        "subtitles": [s for s in streams if s["codec_type"] == "subtitle"],
        "format": data.get("format", {}).get("format_name", ""),
        "technical_flags": flags,
    }


def extract_and_hash(zipped: ZipFile, member, destination: Path) -> str:
    destination.parent.mkdir(parents=True, exist_ok=True)
    partial = destination.with_name(destination.name + ".partial")
    if destination.exists() and destination.stat().st_size != member.file_size:
        raise ValueError("Existing extracted file size differs from source")
    digest = hashlib.sha256()
    try:
        existing = destination.exists()
        with zipped.open(member) as source, (destination.open("rb") if existing else partial.open("wb")) as target:
            for chunk in iter(lambda: source.read(1024 * 1024), b""):
                digest.update(chunk)
                if existing:
                    if target.read(len(chunk)) != chunk:
                        raise ValueError("Existing extracted file differs from source")
                else:
                    target.write(chunk)
        if not existing:
            os.replace(partial, destination)
    finally:
        partial.unlink(missing_ok=True)
    return digest.hexdigest()


def scan(batch: str, category_pack: str, archive_path: Path) -> None:
    rows = []
    target = (WORK_VIDEOS / batch).resolve()
    seen: set[str] = set()
    with ZipFile(archive_path) as zipped:
        for member in zipped.infolist():
            if member.is_dir():
                continue
            name = member.filename
            if not member.flag_bits & 0x800:
                name = name.encode("cp437").decode("gbk", errors="replace")
            relative = PurePosixPath(name.replace("\\", "/"))
            parts = relative.parts[1:] if relative.parts[0] == batch else relative.parts
            if relative.is_absolute() or not parts or any(p in ("..", ".") or ":" in p for p in parts):
                raise ValueError(f"Unsafe archive member: {name}")
            destination = target.joinpath(*parts).resolve()
            if not destination.is_relative_to(target) or str(destination).casefold() in seen:
                raise ValueError(f"Unsafe or duplicate archive path: {name}")
            seen.add(str(destination).casefold())
            key, url = source_from_name(destination)
            row = {
                "id": f"{batch}_{len(rows) + 1:03d}",
                "package": batch,
                "category_pack": category_pack,
                "member": name,
                "path": str(destination),
                "size": member.file_size,
                "source_key": key,
                "source_url_from_filename": url,
                "technical_flags": [],
            }
            try:
                row["sha256"] = extract_and_hash(zipped, member, destination)
                if destination.suffix.lower() in MEDIA:
                    row.update(probe(destination))
                else:
                    row["technical_flags"].append("NON_MEDIA")
            except (OSError, ValueError, subprocess.TimeoutExpired) as exc:
                row["technical_flags"].append("EXTRACT_OR_PROBE_ERROR")
                row["error"] = str(exc)
            rows.append(row)
    atomic_text(OUTPUT / f"screen_{batch}.json", lambda s: json.dump(rows, s, ensure_ascii=False, indent=2))
    print(batch, "complete", len(rows), flush=True)


def catalog_rows(catalog_paths: list[Path]) -> list[dict]:
    records = {}
    query = "SELECT id, source_key, media_sha256, payload FROM library_assets UNION ALL SELECT id, source_key, media_sha256, payload FROM candidates"
    for catalog in catalog_paths:
        if not catalog.is_file():
            continue
        with sqlite3.connect(catalog.as_uri() + "?mode=ro", uri=True) as connection:
            for id_, key, sha, payload in connection.execute(query):
                records.setdefault(id_, dict(json.loads(payload), id=id_, source_key=key, media_sha256=sha))
    return list(records.values())


def summarize(batches: list[str], catalog_paths: list[Path]) -> None:
    available = [b for b in batches if (OUTPUT / f"screen_{b}.json").exists()]
    rows = [row for b in available for row in json.loads((OUTPUT / f"screen_{b}.json").read_text(encoding="utf-8"))]
    previous = catalog_rows(catalog_paths)
    sha_groups, source_groups = defaultdict(list), defaultdict(list)
    old_sha, old_source = defaultdict(list), defaultdict(list)
    for row in rows:
        row["source_key"], row["source_url_from_filename"] = source_from_name(Path(row["path"]))
        if row.get("sha256"):
            sha_groups[row["sha256"]].append(row["id"])
        if row["source_key"]:
            source_groups[row["source_key"]].append(row["id"])
    for row in previous:
        if row.get("media_sha256"):
            old_sha[row["media_sha256"]].append(row["id"])
        if key := source_from_catalog(row):
            old_source[key].append(row["id"])
    for row in rows:
        sha, key = row.get("sha256"), row["source_key"]
        row["batch_sha_matches"] = [i for i in sha_groups.get(sha, []) if i != row["id"]]
        row["batch_source_matches"] = [i for i in source_groups.get(key, []) if i != row["id"]]
        row["snapshot_sha_matches"] = old_sha.get(sha, [])
        row["snapshot_source_matches"] = old_source.get(key, [])
        row["source_key_status"] = "filename_inferred" if key else "unknown"
        row["content_review"] = "pending" if not row["technical_flags"] else "not_started"
    fields = [
        "id", "package", "category_pack", "member", "path", "size", "duration_sec", "width", "height", "codec", "format",
        "audio", "subtitles", "sha256", "source_key", "source_url_from_filename", "source_key_status",
        "batch_sha_matches", "batch_source_matches", "snapshot_sha_matches", "snapshot_source_matches",
        "technical_flags", "content_review", "error",
    ]

    def write_csv(stream, items):
        writer = csv.DictWriter(stream, fieldnames=fields, extrasaction="ignore")
        writer.writeheader()
        writer.writerows({k: json.dumps(v, ensure_ascii=False) if isinstance(v, list) else v for k, v in row.items()} for row in items)

    for batch in available:
        selection = [r for r in rows if r["package"] == batch]
        atomic_text(OUTPUT / f"screen_{batch}.json", lambda s: json.dump(selection, s, ensure_ascii=False, indent=2))
        atomic_text(OUTPUT / f"screen_{batch}.csv", lambda s: write_csv(s, selection))
    atomic_text(OUTPUT / "batch_technical_screen_and_dedup.csv", lambda s: write_csv(s, rows))
    summary = {
        "packages_scanned": available,
        "snapshot_records": len(previous),
        "sha256_coverage": sum(bool(r.get("sha256")) for r in rows),
        "exact_sha_groups": {k: v for k, v in sha_groups.items() if len(v) > 1},
        "source_key_groups": {k: v for k, v in source_groups.items() if len(v) > 1},
        "packages": {
            batch: {
                "rows": len(sel := [r for r in rows if r["package"] == batch]),
                "technical_clear": sum(not r["technical_flags"] for r in sel),
                "flags": dict(Counter(f for r in sel for f in r["technical_flags"])),
                "snapshot_sha_hits": sum(bool(r["snapshot_sha_matches"]) for r in sel),
                "snapshot_source_hits": sum(bool(r["snapshot_source_matches"]) for r in sel),
            }
            for batch in available
        },
    }
    atomic_text(OUTPUT / "screen_summary.json", lambda s: json.dump(summary, s, ensure_ascii=False, indent=2))
    print(json.dumps(summary, ensure_ascii=False), flush=True)


def main() -> None:
    parser = argparse.ArgumentParser(description="Extract, probe, and deduplicate raw VideoQA video archives.")
    parser.add_argument("batches", nargs="*", help="Batch names matching <RAW_ARCHIVE_DIR>/<batch>.zip")
    parser.add_argument("--category", default="General", help="Default category label for scanned batches")
    parser.add_argument("--catalog", type=Path, action="append", default=[], help="Additional catalog.sqlite paths")
    args = parser.parse_args()
    OUTPUT.mkdir(parents=True, exist_ok=True)
    catalogs = CATALOGS + args.catalog
    for batch in args.batches:
        scan(batch, DEFAULT_BATCHES.get(batch, args.category), ARCHIVE_DIR / f"{batch}.zip")
    summarize(args.batches or list(DEFAULT_BATCHES), catalogs)


if __name__ == "__main__":
    main()
