"""Initialize FFmpeg once on Windows from the published Gyan release."""
import hashlib
import os
from pathlib import Path
import shutil
import tempfile
from urllib.request import urlopen
import zipfile

ROOT = Path(__file__).resolve().parents[1]
DEST = ROOT / 'runtime' / 'ffmpeg'
URL = 'https://www.gyan.dev/ffmpeg/builds/packages/ffmpeg-9.1-essentials_build.zip'
SHA256 = 'b9bbbb3acece000cbeec994f856649354e52c773807841e78908374b24d658fd'


def main():
    if all((DEST / name).is_file() for name in ('ffmpeg.exe', 'ffprobe.exe')):
        return
    if all(shutil.which(name) for name in ('ffmpeg', 'ffprobe')):
        return
    print('First launch: downloading FFmpeg and ffprobe (114 MiB).', flush=True)
    DEST.parent.mkdir(exist_ok=True)
    with tempfile.TemporaryDirectory(prefix='ffmpeg-setup-', dir=DEST.parent) as directory:
        scratch = Path(directory)
        archive = scratch / 'ffmpeg.zip'
        digest = hashlib.sha256()
        downloaded = 0
        next_update = 0
        with urlopen(URL, timeout=120) as response, archive.open('wb') as output:
            while chunk := response.read(1024 * 1024):
                output.write(chunk)
                digest.update(chunk)
                downloaded += len(chunk)
                if downloaded >= next_update:
                    print(f'FFmpeg download: {downloaded // 1048576} MiB', flush=True)
                    next_update = downloaded + 5 * 1024**2
        if digest.hexdigest() != SHA256:
            raise ValueError('FFmpeg archive integrity check failed.')
        with zipfile.ZipFile(archive) as source:
            staged = scratch / 'bin'
            staged.mkdir()
            for name in ('ffmpeg.exe', 'ffprobe.exe'):
                location = next(item for item in source.namelist() if item.endswith('/bin/'+name))
                with source.open(location) as incoming, (staged/name).open('wb') as outgoing:
                    shutil.copyfileobj(incoming, outgoing)
            for location in source.namelist():
                if location.endswith(('/LICENSE','/LICENSE.txt','/COPYING')):
                    (staged/'LICENSE.txt').write_bytes(source.read(location))
                    break
        DEST.mkdir(exist_ok=True)
        for file in staged.iterdir():
            file.replace(DEST/file.name)
    print('FFmpeg is ready.', flush=True)


if __name__ == '__main__':
    try:
        main()
    except (OSError, ValueError, zipfile.BadZipFile, StopIteration) as error:
        raise SystemExit(f'FFmpeg setup failed. Reopen Start-Windows.bat to retry. {error}')
