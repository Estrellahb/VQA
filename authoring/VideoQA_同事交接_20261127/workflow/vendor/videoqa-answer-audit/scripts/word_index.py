#!/usr/bin/env python3
"""Index spoken-word candidates in a bounded source interval or inspect a local acoustic boundary."""
import argparse
from array import array
from decimal import Decimal, ROUND_CEILING
import json
import math
import os
from pathlib import Path
import re
import sys
import tempfile
from types import SimpleNamespace
import wave

from media import extract, seconds
from speech import transcribe


# Contractions and lexical hyphenated compounds count as single words.
WORD = re.compile(r"[^\W_]+(?:['’ʼ‐‑-][^\W_]+)*")
NORMALIZE = str.maketrans({"’": "'", "ʼ": "'", "‐": "-", "‑": "-"})
NOISE = re.compile(r"\[[^\]]*\]|\((?:music|upbeat music|laughter|applause|silence)\)", re.I)


def normalized(word):
    return word.casefold().translate(NORMALIZE)


def parse_words(segments, offset, duration):
    """Map character spans back to BPE pieces; the first piece supplies the anchor."""
    words = []
    for seg in segments:
        chars, positions = [], []
        for token in seg.get("tokens", []):
            spelling = token["text"]
            # v1.6.2 multilingual model: ordinary BPE pieces precede EOT (id 50257).
            if token["id"] >= 50257:
                continue
            dtw = token.get("t_dtw", -1)
            anchor = None
            if isinstance(dtw, (int, float)) and 0 <= dtw / 100 < duration:
                anchor = round(offset + dtw / 100, 6)
            # Some tokens cover more than one lexical unit. Only the first can
            # have an independent token anchor.
            first = WORD.search(spelling)
            piece = [None] * len(spelling)
            if first:
                piece[first.start()] = anchor
            chars.append(spelling)
            positions.extend(piece)
        joined = NOISE.sub(lambda m: " " * len(m[0]), "".join(chars))
        for match in WORD.finditer(joined):
            words.append((match[0], positions[match.start()], seg))
    return words


def candidates(segments, start, duration, targets):
    words = parse_words(segments, start, duration)
    rows = []
    for i, (word, anchor, seg) in enumerate(words):
        if targets and normalized(word) not in targets:
            continue
        row = {"word": word, "previous": words[i-1][0] if i else None,
               "next": words[i+1][0] if i+1 < len(words) else None,
               "dtw_anchor_sec": anchor}
        if anchor is None:
            timing = seg["offsets"]
            row["segment_search_sec"] = [round(start + max(0.0, min(duration, timing[key] / 1000)), 6)
                                         for key in ("from", "to")]
        rows.append(row)
    return rows


def read_clip(args, begin, end, path, scratch, *, include_text=False):
    request = SimpleNamespace(action="audio", source=args.video, out=path, track=args.track,
                              start=begin, end=end)
    record = extract(request, path, scratch)
    duration = record["end_sec"] - record["start_sec"]
    segments = transcribe(path, record["start_sec"], args.language, args.threads, alignment=True)
    result = {"decoded_sec": [record["start_sec"], record["end_sec"]],
              "decoded_to_requested_end": float(end) - record["end_sec"] <= 1/16000,
              "candidates": candidates(segments, record["start_sec"], duration, args.targets)}
    if include_text:
        result["transcript"] = " ".join(seg["text"].strip() for seg in segments)
    return result


def acoustic_profile(path, wav_start, begin, end):
    """Nonoverlapping 10 ms PCM windows; a first difference highlights short consonants."""
    with wave.open(str(path), "rb") as wav:
        rate = wav.getframerate()
        first = max(0, round((begin - wav_start) * rate))
        last = min(wav.getnframes(), round((end - wav_start) * rate))
        if first >= last:
            return None
        wav.setpos(first)
        samples = array("h")
        samples.frombytes(wav.readframes(last - first))
    if sys.byteorder != "little":
        samples.byteswap()
    step = rate // 100
    rows = []
    for idx in range(0, len(samples), step):
        frame = samples[idx:idx + step]
        energy = sum(x*x for x in frame) / len(frame)
        diff = sum((b-a)**2 for a, b in zip(frame, frame[1:])) / max(1, len(frame)-1)
        rows.append([round(10 * math.log10(max(x, 1) / 32768**2), 1) for x in (energy, diff)])
    return {"start_sec": round(wav_start + first/rate, 6), "step_sec": step/rate,
            "columns": ["rms_dbfs", "first_difference_rms_dbfs"], "rows": rows}


def overlapping_windows(start, end, width):
    if end - start <= width:
        yield start, end
        return
    stride = width - min(Decimal(4), width / 3)
    distance = end - start - width
    steps = int((distance / stride).to_integral_value(rounding=ROUND_CEILING))
    # Spread the shifts evenly and anchor the final window at the requested end.
    # This keeps even a fraction-of-a-second tail inside a full contextual window.
    for i in range(steps + 1):
        begin = start + distance * i / steps
        yield begin, begin + width


def run(args, scratch):
    wav = scratch / "clip.wav"
    result = {"source": str(args.video.resolve()), "track": args.track,
              "requested_sec": [float(args.start), float(args.end)],
              "targets": sorted(args.targets),
              "timing": "DTW anchors locate candidates in source seconds. The first audible sound, "
                        "range/cut membership and completeness require checking the source audio."}
    if args.window_sec is not None:
        windows = []
        for begin, end in overlapping_windows(args.start, args.end, args.window_sec):
            partial = read_clip(args, begin, end, wav, scratch, include_text=True)
            windows.append({"requested_sec": [float(begin), float(end)], **partial})
        result.update(window_sec=float(args.window_sec), windows=windows,
                      interpretation="Overlapping windows can detect the same occurrence. Reconcile "
                                     "matches by time and spoken neighbors; window counts cannot be summed.")
    elif args.focus is not None:
        result.update(focus_sec=float(args.focus), passes=[])
        # Change both left and right context. Restrict every decoded sample to the
        # requested range (and consequently to any causal cutoff).
        windows = [(max(args.start, args.focus - before), min(args.end, args.focus + after))
                   for before, after in ((Decimal("2.8"), Decimal("2.0")),
                                         (Decimal("1.7"), Decimal("3.1")))]
        for begin, end in dict.fromkeys(windows):
            partial = read_clip(args, begin, end, wav, scratch, include_text=True)
            result["passes"].append(partial)
            if "acoustic_profile" not in result:
                result["acoustic_profile"] = acoustic_profile(
                    wav, float(begin), float(args.focus) - 0.75, float(args.focus) + 0.75)
        result["interpretation"] = ("Aligned words from shifted windows are same-model hypotheses. "
                                    "10 ms PCM energy and first differences show possible acoustic changes, "
                                    "including background sounds. They cannot identify the word by themselves.")
    else:
        result.update(read_clip(args, args.start, args.end, wav, scratch))
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("video", type=Path)
    parser.add_argument("--start", type=seconds, required=True)
    parser.add_argument("--end", type=seconds, required=True)
    parser.add_argument("--target", action="append", default=[], help="standalone word, repeatable; omit for all")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--focus", type=seconds, help="perform local shifted-window and PCM inspection only")
    mode.add_argument("--window-sec", type=seconds, help="scan overlapping windows of this many seconds (minimum 4)")
    parser.add_argument("--track", type=int, default=0)
    parser.add_argument("--language", default="en", help="Whisper language code, e.g. en or auto")
    parser.add_argument("--threads", type=int, default=min(os.cpu_count() or 1, 4))
    parser.add_argument("--cutoff", type=seconds)
    parser.add_argument("--out", type=Path, help="save JSON; otherwise print to stdout")
    args = parser.parse_args()
    if args.end - args.start < Decimal(1)/16000 or args.end - args.start > 900:
        parser.error("Choose a range from one audio sample to 900 s (up to 28.8 MB of temporary PCM).")
    if args.cutoff is not None and args.end > args.cutoff:
        parser.error("--end exceeds the permitted cutoff")
    if args.window_sec is not None and args.window_sec < 4:
        parser.error("--window-sec must be at least 4 seconds to retain local word context")
    if args.focus is not None and not args.start <= args.focus < args.end:
        parser.error("--focus must be in [start,end)")
    if args.track < 0 or args.threads < 1:
        parser.error("Choose a nonnegative track and a positive thread count.")
    if any(WORD.fullmatch(t) is None for t in args.target):
        parser.error("Each --target must be a single word, e.g. and, it's, or mix.")
    if args.out and args.out.resolve() == args.video.resolve():
        parser.error("The JSON output must be distinct from the video.")
    args.targets = {normalized(t) for t in args.target}
    try:
        with tempfile.TemporaryDirectory(prefix="videoqa-word-") as temp:
            result = run(args, Path(temp))
        data = json.dumps(result, ensure_ascii=False, allow_nan=False)
        if args.out:
            args.out.parent.mkdir(parents=True, exist_ok=True)
            with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=args.out.parent,
                                             delete=False) as dest:
                tmp = Path(dest.name)
                try:
                    dest.write(data + "\n")
                    dest.close()
                    tmp.replace(args.out)
                finally:
                    tmp.unlink(missing_ok=True)
        else:
            print(data)
    except (OSError, EOFError, wave.Error, ValueError, KeyError) as exc:
        parser.exit(1, f"word_index: {exc}\n")


if __name__ == "__main__":
    main()
