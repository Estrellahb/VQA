#!/usr/bin/env python3
"""Build the bundled FFmpeg source offline on macOS or Linux."""
import argparse
import hashlib
import os
from pathlib import Path
import platform
import shlex
import shutil
import subprocess
import tarfile
import tempfile


VENDOR = Path(__file__).resolve().parents[1] / "vendor"
ARCHIVE = VENDOR / "ffmpeg-9.0.2.tar.xz"
SOURCE_SHA256 = "8c3850283eb25fa026482078a04051e0be17347b09ef81a0849bec15a96e002e"


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    target = f"{platform.system().lower()}-{platform.machine().lower()}"
    parser.add_argument("--out", type=Path, help="output FFmpeg executable (FFprobe goes beside it)")
    parser.add_argument("--jobs", type=int, default=min(os.cpu_count() or 2, 8))
    parser.add_argument("--linux-arch", choices=("x86_64", "aarch64"),
                        help="release build for Linux using Zig and its bundled musl toolchain")
    parser.add_argument("--zig", default="zig", help="path to Zig for a cross build")
    args = parser.parse_args()
    if args.jobs < 1:
        parser.error("--jobs must be positive")
    if hashlib.sha256(ARCHIVE.read_bytes()).hexdigest() != SOURCE_SHA256:
        parser.error("FFmpeg source checksum mismatch")
    with tempfile.TemporaryDirectory(prefix="videoqa-ffmpeg-") as work:
        with tarfile.open(ARCHIVE, "r:xz") as archive:
            # This is the exact, pinned upstream release, verified above.
            archive.extractall(work)
        source = Path(work) / "ffmpeg-9.0.2"
        configure = [
            "./configure", "--disable-everything", "--disable-autodetect",
            "--disable-network", "--disable-doc", "--disable-debug", "--disable-x86asm",
            "--disable-ffplay", "--disable-avdevice",
            "--enable-ffmpeg", "--enable-ffprobe", "--enable-protocol=file,pipe",
            "--enable-demuxer=mov,matroska,avi,mpegts,mpegps,flv,wav,mp3,aac,ogg,srt,ass,webvtt",
            "--enable-parser=h264,hevc,mpeg4video,mpegvideo,mpegaudio,aac,ac3,opus,vorbis,vp8,vp9",
            "--enable-decoder=h264,hevc,mpeg1video,mpeg2video,mpeg4,mjpeg,vp8,vp9,aac,aac_latm,mp3,ac3,eac3,opus,vorbis,flac,alac,pcm_s16le,pcm_s24le,pcm_f32le,movtext,subrip,ass,ssa,webvtt",
            "--enable-encoder=mjpeg,pcm_s16le,subrip", "--enable-muxer=image2,wav,srt",
            "--enable-filter=select,showinfo,scale,crop,format,aformat,aresample,asetpts,anull,null,trim,atrim,transpose,hflip,vflip,rotate",
        ]
        if args.linux_arch:
            zig = shutil.which(args.zig)
            if zig is None:
                parser.error("Zig was not found")
            target = "linux-" + args.linux_arch
            cc = Path(work) / "target-cc"
            cc.write_text(f"#!/bin/sh\nexec {shlex.quote(zig)} cc -target {args.linux_arch}-linux-musl \"$@\"\n")
            cc.chmod(0o700)
            configure.extend(["--enable-cross-compile", "--target-os=linux", f"--arch={args.linux_arch}",
                              f"--cc={cc}", f"--ld={cc}", f"--ar={zig} ar", f"--ranlib={zig} ranlib",
                              "--extra-ldflags=-static -s", "--disable-stripping", "--pkg-config=false"])
        elif platform.system() == "Darwin":
            configure.extend(["--extra-cflags=-mmacosx-version-min=13.0",
                              "--extra-ldflags=-mmacosx-version-min=13.0"])
        subprocess.run(configure, cwd=source, check=True)
        subprocess.run(["make", f"-j{args.jobs}", "ffmpeg", "ffprobe"], cwd=source, check=True)
        result = (args.out or VENDOR / "bin" / target / "ffmpeg").resolve()
        result.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=result.parent) as stage:
            for name in ("ffmpeg", "ffprobe"):
                shutil.copy2(source / name, Path(stage) / name)
            for name, path in (("ffmpeg", result), ("ffprobe", result.with_name("ffprobe"))):
                (Path(stage) / name).replace(path)
                print(path)


if __name__ == "__main__":
    main()
