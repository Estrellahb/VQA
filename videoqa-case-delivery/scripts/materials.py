"""Read loose files or explicitly selected ZIP members without unpacking source folders."""
from contextlib import contextmanager
import hashlib
from pathlib import Path
import shutil
import tempfile
from zipfile import ZipFile

def require(ok, message):
    if not ok:
        raise ValueError(message)

def digest(stream):
    stream.seek(0)
    h=hashlib.sha256()
    for block in iter(lambda:stream.read(1024*1024),b""):
        h.update(block)
    stream.seek(0)
    return h.hexdigest()

@contextmanager
def source(base, ref):
    parts=ref.split("::")
    stream=(base/parts[0]).open("rb")
    try:
        for member in parts[1:]:
            with ZipFile(stream) as archive:
                require(archive.namelist().count(member)==1,f"ZIP 成员缺失或重名 {member}")
                dest=tempfile.SpooledTemporaryFile(max_size=4*1024*1024)
                try:
                    with archive.open(member) as src:
                        shutil.copyfileobj(src,dest)
                    dest.seek(0)
                except BaseException:
                    dest.close()
                    raise
            stream.close()
            stream=dest
        yield stream
    finally:
        stream.close()

def component(s):
    require(isinstance(s,str) and s.strip()==s and s and s not in {".",".."}
            and not any(c in '<>:"/\\|?*' or ord(c)<32 for c in s)
            and not s.endswith("."),f"不适合用于归档的名称 {s!r}")
    return s

def items_for(doc):
    items={}
    for q in doc["questions"]+[q for group in doc.get("dialogues",[]) for q in group]:
        for a in q.get("instances",[q]):
            key=component(a.get("instance_id",q["question_id"]))
            require(key.casefold() not in {i.casefold() for i in items},f"同一视频存在重复实例编号 {key}")
            items[key]=(q,a)
    require(items,"题包未列出作答实例")
    return items

