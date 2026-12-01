"""Repair the Gemini exporter's mis-typed text formula caches, and verify its source CSV."""
import csv
from io import BytesIO, StringIO
import re
from xml.etree import ElementTree as ET
from zipfile import ZipFile
from openpyxl import load_workbook
from materials import require

NS="{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"


def repair(source_bytes, csv_bytes, target):
    changes={}
    with ZipFile(BytesIO(source_bytes)) as book:
        for name in book.namelist():
            if not re.fullmatch(r"xl/worksheets/sheet\d+\.xml",name): continue
            raw=book.read(name)
            for c in ET.fromstring(raw).iter(NS+"c"):
                v=c.findtext(NS+"v")
                if c.get("t","n")!="n" or c.find(NS+"f") is None or not v: continue
                try: float(v); continue
                except ValueError: pass
                # Change only the affected cell's type attribute, preserving XML namespace declarations.
                coord=c.attrib["r"].encode("ascii")
                pattern=rb'<c\b(?=[^>]*\br="'+re.escape(coord)+rb'")[^>]*>'
                def mark(match):
                    tag=match[0]
                    return tag.replace(b't="n"',b't="str"') if b't="n"' in tag else tag[:-1]+b' t="str">'
                raw,num=re.subn(pattern,mark,raw)
                require(num==1,"无法唯一定位源单元格 "+c.attrib["r"])
                changes[name]=raw
        if not changes: return False
        with ZipFile(target,"w") as out:
            for info in book.infolist():
                out.writestr(info,changes.get(info.filename,book.read(info)))
    rows=csv.DictReader(StringIO(csv_bytes.decode("utf-8-sig")))
    expected={}
    for r in rows:
        k=(r["model"],r["round"],r["item_id"])
        require(k not in expected,"评分源 CSV 键重复")
        expected[k]=(r["judgement"],float(r["score"]) if r["score"] else None)
    bk=load_workbook(target,read_only=True,data_only=True)
    try:
        detail=iter(bk["逐题结果"].values)
        for header in detail:
            if all(x in header for x in ("模型","轮次","题号","判定","得分")): break
        else: raise ValueError("请为此源表显式映射评分列")
        pos=[header.index(x) for x in ("模型","轮次","题号","判定","得分")]
        seen=set()
        for row in detail:
            if not row[pos[0]]: continue
            m,n,i,v,s=(row[j] for j in pos)
            k=(m,n,i)
            require(k not in seen and k in expected and expected[k]==(v,s),"修复表与源 CSV 的逐项判定或分数不一致："+str(k))
            seen.add(k)
        require(seen==set(expected),"评分位置覆盖与源 CSV 不符")
    finally:
        bk.close()
    return True
