#!/usr/bin/env python3
"""Repackage an immutable production video version with the current editable reviewer page."""
from __future__ import annotations

import argparse
import json
import shutil
import tempfile
import zipfile
from pathlib import Path

from build_review import build, digest


def package(source: Path, output: Path) -> dict:
    if output.exists():
        raise ValueError(f'output already exists: {output}')
    manifest = json.loads((source / 'review_manifest.json').read_text(encoding='utf-8'))
    if len(manifest.get('videos', [])) != 1:
        raise ValueError('one source video version required')
    item = manifest['videos'][0]
    file_names = ['video.mp4', 'questions.json', 'questions.bilingual.json', 'audit.production.json', 'review_manifest.json']
    for optional in ('poster_path', 'subtitles_path'):
        if item.get(optional):
            name = Path(item[optional]).name
            if name != item[optional]:
                raise ValueError(f'unsafe {optional}: {item[optional]}')
            file_names.append(name)
    for name in file_names:
        if not (source / name).is_file():
            raise ValueError(f'missing source file: {name}')
    output.parent.mkdir(parents=True, exist_ok=True)
    folder = source.parent.name + '_' + source.name + '_editable_review'
    with tempfile.TemporaryDirectory(prefix='videoqa-review-', dir=output.parent) as temp:
        stage = Path(temp) / folder
        stage.mkdir()
        for name in file_names:
            shutil.copy2(source / name, stage / name)
        build(stage / 'review_manifest.json', stage / 'review.html')
        (stage / 'source_info.json').write_text(json.dumps({
            'kind': 'editable_review_copy', 'source_video_version': source.parent.name + '/' + source.name,
            'source_card_sha256': digest(source / 'questions.bilingual.json'),
            'source_audit_sha256': digest(source / 'audit.production.json'),
            'source_video_sha256': digest(source / 'video.mp4'),
        }, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
        (stage / 'README.txt').write_text(
            '视频 QA 可编辑审核包；完整解压后，用 Chrome/Edge 打开 review.html。\n'
            '在右侧修改中英题干、答案、子类、时点、依赖和证据；可丢弃此题，或点“丢弃并重写”人工补题。\n'
            '审核结束可点击右上角“保存到题卡文件”，选择本解压文件夹并允许写入。\n'
            '保存会核对来源，覆盖本副本的中英题卡与 review.html，并自动生成 before-review 备份；不足10题时不能保存。\n'
            '也可点击“导出修改稿”回传 videoqa-review-edits.json；浏览器暂存只用于本机继续编辑。\n'
            '作者导入修改稿后，须重新审核和测试；旧结果不继承。本包不是正式供应商提交包。\n',
            encoding='utf-8')
        with zipfile.ZipFile(output, 'w', allowZip64=True) as archive:
            for path in sorted(stage.iterdir()):
                archive.write(path, folder + '/' + path.name,
                              compress_type=zipfile.ZIP_STORED if path.suffix == '.mp4' else zipfile.ZIP_DEFLATED)
    with zipfile.ZipFile(output) as archive:
        if archive.testzip() is not None:
            raise ValueError('ZIP CRC failed')
        if {folder + '/review.html', folder + '/video.mp4'} - set(archive.namelist()):
            raise ValueError('ZIP missing review page or video')
    return {'output': str(output), 'bytes': output.stat().st_size, 'video': source.parent.name,
            'source_card_sha256': digest(source / 'questions.bilingual.json')}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--source', type=Path, required=True, help='Frozen videos/VQAxxxxxx/rxxx directory')
    parser.add_argument('--output', type=Path, required=True, help='New reviewer ZIP path')
    args = parser.parse_args()
    try:
        print(json.dumps(package(args.source.resolve(), args.output.resolve()), ensure_ascii=False))
    except (OSError, ValueError, KeyError, TypeError) as exc:
        parser.exit(2, f'Packaging refused: {exc}\n')


if __name__ == '__main__':
    main()
