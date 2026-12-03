"""Generate 4-frame timestamped visual preview contact sheets for technically clean candidate videos."""
from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor
from io import BytesIO
import json
from pathlib import Path
import subprocess

from PIL import Image, ImageDraw, ImageFont

from screen_raw import OUTPUT

HERE = Path(__file__).resolve().parent
WIDTH, HEIGHT = 352, 198
FRACTIONS = (0.10, 0.31, 0.56, 0.79)


def _load_font() -> ImageFont.ImageFont:
    for candidate in ("DejaVuSans.ttf", "arial.ttf", "segoeui.ttf"):
        try:
            return ImageFont.truetype(candidate, 16)
        except OSError:
            continue
    return ImageFont.load_default()


def preview(row: dict):
    tiles = []
    for part in FRACTIONS:
        stamp = row["duration_sec"] * part
        args = [
            "ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error", "-ss", f"{stamp:.3f}", "-threads", "2",
            "-i", row["path"], "-map", "0:v:0", "-an", "-frames:v", "1", "-filter_threads", "1",
            "-vf", f"scale={WIDTH}:{HEIGHT}:force_original_aspect_ratio=decrease,pad={WIDTH}:{HEIGHT}:(ow-iw)/2:(oh-ih)/2",
            "-c:v", "mjpeg", "-threads", "1", "-q:v", "3", "-f", "image2pipe", "pipe:1",
        ]
        result = subprocess.run(args, capture_output=True, timeout=35)
        if not result.stdout:
            raise RuntimeError(f"{row['id']} at {stamp:.3f}: {result.stderr.decode('utf-8', 'replace')}")
        tiles.append((stamp, Image.open(BytesIO(result.stdout)).convert("RGB")))
    return row, tiles


def make_previews(batch: str, out_dir: Path | None = None) -> None:
    rows = json.loads((OUTPUT / f"screen_{batch}.json").read_text(encoding="utf-8"))
    rows = [row for row in rows if not row["technical_flags"]]
    directory = (out_dir or (HERE / "previews")) / batch
    directory.mkdir(parents=True, exist_ok=True)
    heading = _load_font()
    per_sheet = 5
    with ThreadPoolExecutor(max_workers=5) as pool:
        for offset in range(0, len(rows), per_sheet):
            selection = rows[offset : offset + per_sheet]
            dest = directory / f'{selection[0]["id"]}-{selection[-1]["id"]}.jpg'
            if dest.exists():
                continue
            sheet = Image.new("RGB", (WIDTH * len(FRACTIONS), (HEIGHT + 25) * len(selection)), "#171720")
            draw = ImageDraw.Draw(sheet)
            for i, (row, tiles) in enumerate(pool.map(preview, selection)):
                for j, (stamp, tile) in enumerate(tiles):
                    x, y = j * WIDTH, i * (HEIGHT + 25)
                    draw.text((x + 6, y + 1), f"{row['id']}  |  {stamp:.1f} s", font=heading, fill="white")
                    sheet.paste(tile, (x, y + 23))
            sheet.save(dest, quality=89)
    print(batch, len(rows), directory, flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("batches", nargs="+")
    parser.add_argument("--out-dir", type=Path, help="Preview output root directory")
    args = parser.parse_args()
    for batch in args.batches:
        make_previews(batch, args.out_dir)
