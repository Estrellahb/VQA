"""Unpack and audit a batch archive of VideoQA reviewer ZIPs into a local hardening workspace."""
from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
from zipfile import ZipFile

WORK = Path(os.environ.get("HARDENING_WORK_DIR", str(Path(__file__).resolve().parent)))
VQA_ROOT = Path(os.environ.get("VQA_ROOT", str(Path(__file__).resolve().parents[2])))
WORKFLOW = Path(
    os.environ.get(
        "AUTHORING_WORKFLOW_DIR",
        str(VQA_ROOT / "authoring" / "VideoQA_同事交接_20261127" / "workflow"),
    )
)
FILES = (
    "video.mp4",
    "questions.json",
    "questions.bilingual.json",
    "audit.production.json",
    "review_manifest.json",
    "review.html",
)


def _import_workflow_helpers():
    if str(WORKFLOW) not in sys.path:
        sys.path.insert(0, str(WORKFLOW))
    from workflow_cli import english_card, rubric_digest, validate_card

    return english_card, rubric_digest, validate_card


def extract_member(archive: ZipFile, member: str, target: Path) -> str:
    digest = hashlib.sha256()
    with archive.open(member) as src, target.open("wb") as dest:
        while chunk := src.read(1024 * 1024):
            digest.update(chunk)
            dest.write(chunk)
    return digest.hexdigest()


def get_json(directory: Path, name: str) -> dict:
    return json.loads((directory / name).read_text(encoding="utf-8-sig"))


def unpack(outer: ZipFile, member, name: str, position: int, work_dir: Path) -> dict:
    english_card, rubric_digest, validate_card = _import_workflow_helpers()
    directory = work_dir / "input" / f"{position:02d}"
    directory.mkdir(parents=True, exist_ok=False)
    review = directory / "review"
    review.mkdir()
    with outer.open(member) as content, ZipFile(content) as source:
        files = [i for i in source.namelist() if not i.endswith("/")]
        expected = {"review/" + p for p in FILES}
        if not expected.issubset(files) or len(files) != len(set(files)):
            raise ValueError(f"{name}: unexpected ZIP members {files!r}")
        extra = sorted(set(files) - expected)
        hashes = {p: extract_member(source, "review/" + p, review / p) for p in FILES}
    card = get_json(review, "questions.bilingual.json")
    english = get_json(review, "questions.json")
    audit = get_json(review, "audit.production.json")
    manifest = get_json(review, "review_manifest.json")
    flags = []
    try:
        counts = validate_card(card)
    except ValueError as exc:
        counts = None
        flags.append(str(exc))
    language = audit.get("language_review", {})
    if english_card(card) != english:
        flags.append("English projection differs")
    if language.get("reviewed_card_sha256") != hashes["questions.bilingual.json"]:
        flags.append("Current bilingual card hash is not recorded")
    if language.get("reviewed_rubric_sha256") != rubric_digest(audit):
        flags.append("Current rubric hash is not recorded")
    if manifest.get("admission") and manifest["admission"].get("video_sha256") != hashes["video.mp4"]:
        flags.append("Legacy admission refers to other media bytes")
    command = [
        "ffprobe", "-v", "error",
        "-show_entries", "format=duration:stream=codec_type,width,height",
        "-of", "json", str(review / "video.mp4"),
    ]
    info = json.loads(subprocess.run(command, capture_output=True, check=True).stdout)
    video = next(stream for stream in info["streams"] if stream.get("codec_type") == "video")
    row = {
        "order": position,
        "package": name,
        "input_bytes": member.file_size,
        "video_id": card["video_id"],
        "title": card["video_title"],
        "review_dir": str(review),
        "input_flags": flags,
        "counts": counts,
        "duration": float(info["format"]["duration"]),
        "width": video["width"],
        "height": video["height"],
        "video_sha256": hashes["video.mp4"],
        "bilingual_sha256": hashes["questions.bilingual.json"],
        "input_quality_contract": manifest.get("quality_contract"),
        "extra_members": extra,
    }
    (directory / "source.json").write_text(json.dumps(row, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    print(f"{position:02d} {member.file_size / 2**20:5.1f} MiB {row['duration']:7.3f}s {row['title']} | {'; '.join(flags)}", flush=True)
    return row


def main() -> None:
    parser = argparse.ArgumentParser(description="Unpack and pre-audit a batch ZIP of reviewer packages for hardening.")
    parser.add_argument("--source", type=Path, required=True, help="Path to outer batch ZIP containing reviewer_*.zip files")
    parser.add_argument("--work-dir", type=Path, default=WORK, help="Local hardening workspace directory")
    parser.add_argument("--expected-count", type=int, default=0, help="Optional expected number of reviewer ZIPs (0 = any)")
    args = parser.parse_args()
    args.work_dir.mkdir(parents=True, exist_ok=True)
    if shutil.disk_usage(args.work_dir).free < 3 * args.source.stat().st_size:
        raise OSError("Insufficient workspace disk space for staging and verified builds")
    with ZipFile(args.source) as outer:
        entries = []
        for member in outer.infolist():
            if member.is_dir():
                continue
            name = member.filename if member.flag_bits & 0x800 else member.filename.encode("cp437").decode("gbk", errors="replace")
            if name.startswith("reviewer_") and name.endswith(".zip"):
                if "/" in name or "\\" in name:
                    raise ValueError(f"Invalid package name {name!r}")
                entries.append((name, member))
        if not entries or len({name for name, _ in entries}) != len(entries):
            raise ValueError("No valid distinct reviewer ZIP entries found")
        if args.expected_count and len(entries) != args.expected_count:
            raise ValueError(f"Expected {args.expected_count} distinct reviewer ZIPs, found {len(entries)}")
        rows = []
        for position, (name, member) in enumerate(sorted(entries, key=lambda item: item[1].file_size), 1):
            record = args.work_dir / "input" / f"{position:02d}" / "source.json"
            if record.exists():
                row = json.loads(record.read_text(encoding="utf-8"))
                if row["package"] != name or row["input_bytes"] != member.file_size:
                    raise ValueError(f"Input inventory changed at position {position}")
            else:
                row = unpack(outer, member, name, position, args.work_dir)
            rows.append(row)
    (args.work_dir / "inventory.json").write_text(json.dumps(rows, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


if __name__ == "__main__":
    main()
