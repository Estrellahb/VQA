"""Validate the exported material against the supplied master and annotation."""
import argparse
import hashlib
import json
from pathlib import Path
from zipfile import ZipFile

def digest(file):
    return hashlib.file_digest(file,"sha256").hexdigest()

def check_export(video, questions, archive):
    with ZipFile(archive) as z:
        if sorted(z.namelist())!=["questions.json","video.mp4"] or z.testzip():
            raise ValueError("导出 ZIP 目录或 CRC 校验异常")
        with z.open("video.mp4") as a, video.open("rb") as b:
            if digest(a)!=digest(b):
                raise ValueError("导出媒体与所选原片不同")
        q=json.loads(z.read("questions.json"))
        original=json.loads(questions.read_bytes())
        if q!=original:
            fields=[k for k in sorted(set(q)|set(original)) if q.get(k)!=original.get(k)]
            raise ValueError(f"导出前后字段发生变化：{fields}。核对后按最终版本质检。")
    with archive.open("rb") as f:
        return {"video_id":q["video_id"],"archive_sha256":digest(f),"same_video":True,"same_annotation":True}

if __name__=="__main__":
    p=argparse.ArgumentParser(description=__doc__)
    for k in ("video","questions","archive"):p.add_argument(k,type=Path)
    a=p.parse_args()
    print(json.dumps(check_export(a.video,a.questions,a.archive),ensure_ascii=False))
