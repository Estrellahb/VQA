"""Atomic progress ledger update and verified reviewer ZIP assembly for batch authoring."""
from __future__ import annotations

import argparse
from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path
import shutil
import tempfile
from zipfile import ZIP_DEFLATED, ZIP_STORED, ZipFile

from screen_raw import OUTPUT

if os.name == "nt":
    import msvcrt
else:
    import fcntl


@contextmanager
def process_lock():
    OUTPUT.mkdir(parents=True, exist_ok=True)
    with (OUTPUT / "process.lock").open("a+b") as lock:
        if os.name == "nt":
            lock.seek(0)
            msvcrt.locking(lock.fileno(), msvcrt.LK_LOCK, 1)
            try:
                yield
            finally:
                lock.seek(0)
                msvcrt.locking(lock.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            fcntl.flock(lock, fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(lock, fcntl.LOCK_UN)


def update_status(video_id: str, status: str, detail: str) -> None:
    if any(ch in video_id + status + detail for ch in "\n\r\t"):
        raise ValueError("Process values must occupy one tab-separated row")
    path = OUTPUT / "process.txt"
    with process_lock():
        previous = path.read_bytes() if path.exists() else b""
        codec = "utf-8-sig" if previous.startswith(b"\xef\xbb\xbf") else "utf-8"
        data = previous.decode(codec)
        lines = data.splitlines(keepends=True)
        indexes = [i for i, line in enumerate(lines) if line.split("\t", 1)[0] == video_id]
        if len(indexes) > 1:
            raise ValueError(f"Duplicate progress entries for {video_id}")
        row = "\t".join([video_id, status, detail])
        if indexes:
            i = indexes[0]
            original = lines[i]
            lines[i] = row + original[len(original.rstrip("\r\n")) :]
        else:
            if lines and not lines[-1].endswith(("\n", "\r")):
                lines.append("\n")
            lines.append(row + "\n")
        if path.exists() and path.read_bytes() != previous:
            raise RuntimeError("process.txt changed during update")
        with tempfile.NamedTemporaryFile(dir=OUTPUT, prefix="process-", delete=False) as staged:
            name = Path(staged.name)
            staged.write("".join(lines).encode(codec))
        try:
            os.replace(name, path)
        finally:
            name.unlink(missing_ok=True)


def sha256_member(archive: ZipFile, member: str) -> str:
    digest = hashlib.sha256()
    with archive.open(member) as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def assemble_review(built: Path, category: str) -> None:
    manifest = json.loads((built / "review_manifest.json").read_text(encoding="utf-8"))
    video_id = manifest["videos"][0]["id"]
    video_hash = manifest["admission"]["video_sha256"]
    inner = built / "case" / (video_id + "_VideoQA.zip")
    rollout = built / "case" / "rollout" / video_id / "questions.json"
    result = OUTPUT / f"reviewer_{category}_{video_id}.zip"
    if result.exists():
        raise FileExistsError(result)
    with ZipFile(inner) as z:
        if sorted(z.namelist()) != ["questions.json", "video.mp4"] or z.testzip() is not None:
            raise ValueError("Invalid workflow case ZIP")
        english = z.read("questions.json")
        if english != rollout.read_bytes() or sha256_member(z, "video.mp4") != video_hash:
            raise ValueError("Workflow outputs do not match the case questions or admitted media")
    with tempfile.NamedTemporaryFile(dir=OUTPUT, prefix=f"{video_id}-", suffix=".staging", delete=False) as staged:
        stage = Path(staged.name)
    try:
        shutil.copyfile(built / "reviewer.zip", stage)
        with ZipFile(stage, "a", allowZip64=True) as z:
            z.write(inner, inner.relative_to(built).as_posix(), compress_type=ZIP_STORED)
            z.write(rollout, rollout.relative_to(built).as_posix(), compress_type=ZIP_DEFLATED)
        with ZipFile(stage) as z:
            names = set(z.namelist())
            review_files = {
                "video.mp4", "questions.json", "questions.bilingual.json",
                "audit.production.json", "review_manifest.json", "review.html",
            }
            required = {"review/" + file for file in review_files}
            required.update({inner.relative_to(built).as_posix(), rollout.relative_to(built).as_posix()})
            if names != required or len(z.namelist()) != len(names) or z.testzip() is not None:
                raise ValueError("Reviewer ZIP missing required entries or failed CRC")
            if sha256_member(z, "review/video.mp4") != video_hash or z.read("review/questions.json") != english:
                raise ValueError("Reviewer ZIP differs from the admitted media or case")
        stage.rename(result)
    finally:
        stage.unlink(missing_ok=True)
    print(result)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    actions = parser.add_subparsers(dest="action", required=True)
    status = actions.add_parser("status")
    status.add_argument("video_id")
    status.add_argument("status")
    status.add_argument("detail")
    assembly = actions.add_parser("archive")
    assembly.add_argument("built", type=Path)
    assembly.add_argument("category")
    args = parser.parse_args()
    if args.action == "status":
        update_status(args.video_id, args.status, args.detail)
    else:
        assemble_review(args.built, args.category)
