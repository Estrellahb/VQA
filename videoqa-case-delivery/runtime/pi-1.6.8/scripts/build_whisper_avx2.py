"""Build the optional Linux AVX2 executable from the pinned upstream source."""
import argparse
import hashlib
import json
from pathlib import Path
import shutil
import shlex
import subprocess
import tarfile
import tempfile


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--zig", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    zig, output = args.zig.resolve(), args.out.resolve()
    if subprocess.check_output([str(zig), "version"], text=True).strip() != "0.13.0":
        raise ValueError("Use Zig 0.13.0 to reproduce the packaged runtime.")
    vendor = Path(__file__).resolve().parents[1] / "vendor" / "whisper"
    source = vendor / "whisper-v1.6.2.tar.gz"
    provenance = json.loads((vendor / "provenance.json").read_text())
    if hashlib.sha256(source.read_bytes()).hexdigest() != provenance["sha256"][source.name]:
        raise ValueError("Upstream source checksum does not match provenance.")
    common = ["-O3", "-DNDEBUG", "-fPIC", "-D_GNU_SOURCE", "-D_XOPEN_SOURCE=600", "-pthread",
              "-mavx2", "-mfma", "-mf16c", "-msse3", "-mssse3", "-msse4.1", "-msse4.2"]
    cflags = ["-I.", *common, "-std=c11"]
    cxxflags = ["-I.", "-I./examples", *common, "-std=c++11"]
    objects = ["ggml.o", "ggml-alloc.o", "ggml-backend.o", "ggml-quants.o", "whisper.o"]
    with tempfile.TemporaryDirectory(prefix="videoqa-whisper-build-") as temporary:
        root = Path(temporary)
        with tarfile.open(source, "r:gz") as archive:
            for entry in archive:
                if not entry.isfile():
                    continue
                relative = Path(entry.name)
                if relative.is_absolute() or ".." in relative.parts:
                    raise ValueError("Unsafe upstream source path.")
                destination = root / relative
                destination.parent.mkdir(parents=True, exist_ok=True)
                with archive.extractfile(entry) as src, destination.open("wb") as dst:
                    shutil.copyfileobj(src, dst)
        build = root / "whisper.cpp-1.6.2"
        compiler = shlex.quote(str(zig))
        subprocess.run(["make", "-j4", *objects, "UNAME_S=Linux", "UNAME_M=x86_64", "UNAME_P=x86_64",
                        "CPUINFO_CMD=true", f"CC={compiler} cc -target x86_64-linux-musl",
                        f"CXX={compiler} c++ -target x86_64-linux-musl", "CFLAGS=" + " ".join(cflags),
                        "CXXFLAGS=" + " ".join(cxxflags), "LDFLAGS=-static -s -pthread",
                        "WHISPER_NO_METAL=1", "WHISPER_NO_ACCELERATE=1"], cwd=build, check=True)
        target = build / "main"
        subprocess.run([str(zig), "c++", "-target", "x86_64-linux-musl", *cxxflags,
                        "examples/main/main.cpp", "examples/common.cpp", "examples/common-ggml.cpp",
                        "examples/grammar-parser.cpp", *objects, "-o", str(target), "-static", "-s", "-pthread"],
                       cwd=build, check=True)
        output.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(target, output)
        output.chmod(0o755)
    print(json.dumps({"file": str(output), "sha256": hashlib.sha256(output.read_bytes()).hexdigest()}))


if __name__ == "__main__":
    main()
