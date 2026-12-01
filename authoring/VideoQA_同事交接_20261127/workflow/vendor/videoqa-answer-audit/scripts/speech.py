"""Transcribe a PCM clip locally and map the segments to the source video."""

import argparse
import hashlib
import json
import math
import os
import platform
import shutil
import subprocess
import sys
import tarfile
import tempfile
import wave
from pathlib import Path


VENDOR = Path(__file__).resolve().parents[1] / "vendor" / "whisper"
ARCHIVE = VENDOR / "whisper-v1.6.2.tar.gz"
MODEL = VENDOR / "ggml-base-q5_1.bin"


def verify_asset(path, hashes):
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    if digest.hexdigest() != hashes[path.name]:
        raise ValueError(f"Bundled file failed its SHA-256 check: {path.name}")


def run_checked(args, **kwargs):
    result = subprocess.run(args, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, **kwargs)
    if result.returncode:
        detail = result.stderr.decode("utf-8", errors="replace")[-1800:]
        raise ValueError(f"{Path(args[0]).name} exited {result.returncode}: {detail}")


def linux_avx2_supported(cpuinfo=None):
    if cpuinfo is None:
        try:
            cpuinfo = Path("/proc/cpuinfo").read_text(encoding="ascii")
        except (OSError, UnicodeError):
            return False
    flags = [set(line.partition(":")[2].split()) for line in cpuinfo.splitlines()
             if line.partition(":")[0].strip() == "flags"]
    required = {"avx", "avx2", "fma", "f16c", "ssse3", "sse4_1", "sse4_2"}
    return bool(flags) and all(required <= row and bool(row & {"pni", "sse3"}) for row in flags)


def cpu_cli(hashes, scratch):
    system, machine = platform.system(), platform.machine().lower()
    platform_files = {("Darwin", "arm64"): "whisper-macos-arm64",
                      ("Linux", "x86_64"): "whisper-linux-x86_64",
                      ("Linux", "aarch64"): "whisper-linux-aarch64"}
    bundled = platform_files.get((system, machine))
    optimized = "whisper-linux-x86_64-avx2"
    if (system == "Linux" and machine == "x86_64" and (VENDOR / optimized).is_file()
            and linux_avx2_supported()):
        bundled = optimized
    if bundled and (VENDOR / bundled).is_file():
        prebuilt = VENDOR / bundled
        verify_asset(prebuilt, hashes)
        if os.access(prebuilt, os.X_OK):
            return prebuilt
        # Extractors such as Python's zipfile can discard the executable bit.
        executable = scratch / prebuilt.name
        shutil.copyfile(prebuilt, executable)
        executable.chmod(0o700)
        return executable

    if Path("/opt/tapflow/capabilities.json").exists() or (Path("/skills").is_dir() and Path("/reports").is_dir()):
        raise ValueError(f"The skill contains no offline Whisper executable for {system}/{machine}.")

    cache_root = Path(os.environ.get("XDG_CACHE_HOME") or Path.home() / ".cache")
    cache = cache_root / "videoqa-answer-audit"
    cache.mkdir(mode=0o700, parents=True, exist_ok=True)
    target = cache / f"whisper-{hashes[ARCHIVE.name][:12]}-{platform.system()}-{platform.machine()}"
    if os.access(target, os.X_OK):
        return target
    if not shutil.which("make") or not shutil.which("cc") or not shutil.which("c++"):
        raise ValueError("The offline whisper.cpp build requires make, cc and c++ on PATH.")
    verify_asset(ARCHIVE, hashes)
    with tempfile.TemporaryDirectory(prefix="build-", dir=cache) as tmp:
        # The hash pins the complete upstream archive. Copy ordinary source files only.
        with tarfile.open(ARCHIVE, "r:gz") as archive:
            for entry in archive:
                if entry.isfile():
                    name = Path(entry.name)
                    if name.is_absolute() or ".." in name.parts:
                        raise ValueError(f"Invalid archive path: {name}")
                    dest = Path(tmp) / name
                    dest.parent.mkdir(parents=True, exist_ok=True)
                    with archive.extractfile(entry) as source, dest.open("wb") as output:
                        shutil.copyfileobj(source, output)
        build = Path(tmp) / "whisper.cpp-1.6.2"
        print("Building bundled whisper.cpp for this CPU…", file=sys.stderr)
        run_checked(["make", "-j4", "main", "WHISPER_NO_METAL=1", "WHISPER_NO_ACCELERATE=1"], cwd=build)
        (build / "main").replace(target)
    return target


def transcribe(wav_path, offset, language, threads, *, alignment=False):
    with wave.open(str(wav_path), "rb") as wav:
        if (wav.getnchannels(), wav.getframerate(), wav.getsampwidth(), wav.getcomptype()) != (1, 16000, 2, "NONE"):
            raise ValueError("Provide mono, 16 kHz, signed 16-bit PCM WAV from media.py audio.")
        frames = wav.getnframes()
        if frames <= 0:
            raise ValueError("The WAV contains no samples.")
        duration = frames / 16000
    hashes = json.loads((VENDOR / "provenance.json").read_text(encoding="utf-8"))["sha256"]
    verify_asset(MODEL, hashes)
    with tempfile.TemporaryDirectory(prefix="videoqa-asr-") as tmp:
        scratch = Path(tmp)
        cli = cpu_cli(hashes, scratch)
        write_json = ["-ojf", "-dtw", "base"] if alignment else ["-oj"]
        run_checked([
            str(cli), "-ng", "-t", str(threads), "-m", str(MODEL), "-l", language,
            "-f", str(wav_path.resolve()), *write_json, "-of", str(scratch / "transcript"),
        ])
        raw = json.loads((scratch / "transcript.json").read_text(encoding="utf-8"))
    if alignment:
        return raw["transcription"]
    segments = []
    for segment in raw["transcription"]:
        text = segment["text"].strip()
        start = max(0.0, segment["offsets"]["from"] / 1000)
        end = min(duration, segment["offsets"]["to"] / 1000)
        if text and start < end:
            segments.append({
                "clip_start_sec": start, "clip_end_sec": end,
                "start_sec": round(offset + start, 6), "end_sec": round(offset + end, 6),
                "text": text,
            })
    return {
        "method": "whisper.cpp v1.6.2 / multilingual base Q5_1 / CPU",
        "engine_binary": cli.name,
        "wav": str(wav_path), "source_offset_sec": offset, "clip_duration_sec": duration,
        "language": raw["result"]["language"], "segments": segments,
        "note": "start_sec/end_sec 已加原片起点。ASR 时间为近似值；专名、数字、说话人及未检出的词请回听原音核验。",
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("wav", type=Path, help="16 kHz mono PCM16 WAV")
    parser.add_argument("--offset", type=float, default=0, help="clip start in original video seconds")
    parser.add_argument("--language", default="auto", help="Whisper language code, e.g. zh, en or auto")
    parser.add_argument("--threads", type=int, default=min(os.cpu_count() or 1, 4))
    args = parser.parse_args()
    if not math.isfinite(args.offset) or args.offset < 0 or args.threads < 1:
        parser.error("The offset must be finite and nonnegative and the thread count must be positive.")
    try:
        result = transcribe(args.wav, args.offset, args.language, args.threads)
    except (OSError, EOFError, wave.Error, ValueError, KeyError, tarfile.TarError) as exc:
        parser.exit(1, f"speech: {exc}\n")
    print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
