#!/usr/bin/env python3
"""Install the bundled skill for the current user without overwriting another version."""
import argparse
import hashlib
import os
from pathlib import Path
import shutil


def fingerprint(folder):
    h = hashlib.sha256()
    for path in sorted(p for p in folder.rglob('*') if p.is_file()):
        h.update(str(path.relative_to(folder)).encode())
        h.update(path.read_bytes())
    return h.hexdigest()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--skills-dir', type=Path, default=Path(os.environ.get('CODEX_HOME', Path.home()/'.codex'))/'skills')
    args = parser.parse_args()
    source = Path(__file__).parent/'skill'/'video-qa-hard-temporal'
    target = args.skills_dir.expanduser()/'video-qa-hard-temporal'
    if not (source/'SKILL.md').is_file():
        parser.error('bundled skill is missing')
    if target.exists():
        if fingerprint(source) != fingerprint(target):
            parser.error(f'different skill already exists at {target}; back it up or choose --skills-dir')
        print(f'already installed: {target}')
        return
    target.parent.mkdir(parents=True, exist_ok=True)
    shutil.copytree(source, target)
    assert fingerprint(source) == fingerprint(target)
    print(f'installed: {target}')


if __name__ == '__main__':
    main()
