"""Locate original media for a Gemini result inside a user-selected source directory."""
from hashlib import file_digest
import json
from pathlib import Path
import shutil
from zipfile import ZipFile, BadZipFile
from materials import require


def resolve_media(result, root, target):
    with ZipFile(result) as z:
        plan=json.loads(z.read("records/plan.json"))
        card_bytes=z.read("rollout/"+plan["video_id"]+"/questions.json")
        card=json.loads(card_bytes)
    require(root.is_dir(),"素材搜索目录不存在")
    require(card["video_id"]==plan["video_id"],"实测计划的视频编号与题卡不一致")
    expected=plan["video_sha256"]
    # Prefer a matching project ID in the filename, and verify by content in all cases.
    paths=sorted((p for p in root.rglob("*") if p.is_file() and p.suffix.lower() in {".mp4",".zip"}),
                 key=lambda p:(plan["video_id"] not in p.stem,str(p)))
    def take(stream):
        if file_digest(stream,"sha256").hexdigest()!=expected: return False
        stream.seek(0)
        with target.open("xb") as f: shutil.copyfileobj(stream,f)
        return True
    for p in paths:
        if p.suffix.lower()==".mp4":
            with p.open("rb") as f:
                if take(f): return card_bytes,str(p)
            continue
        try:
            with ZipFile(p) as z:
                names=z.namelist()
                media=[n for n in names if n.rsplit("/",1)[-1]=="video.mp4"]
                for n in media:
                    if names.count(n)!=1: continue
                    with z.open(n) as f:
                        if take(f): return card_bytes,str(p)+"::"+n
                for n in names:
                    if not n.lower().endswith("_videoqa.zip") or names.count(n)!=1: continue
                    with z.open(n) as sub,ZipFile(sub) as inner:
                        if inner.namelist().count("video.mp4")!=1: continue
                        with inner.open("video.mp4") as f:
                            if take(f): return card_bytes,str(p)+"::"+n+"::video.mp4"
        except BadZipFile: continue
    raise ValueError("在给定素材目录未找到实测视频 SHA-256 "+expected)
