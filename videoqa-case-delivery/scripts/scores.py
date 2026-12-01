"""Reshape supplied bilingual result sheets without judging answers."""
import re
from io import BytesIO
from pathlib import Path
try:
    from openpyxl import Workbook,load_workbook
except ModuleNotFoundError as exc:
    if exc.name not in {"openpyxl","et_xmlfile"}: raise
    import sys
    wheels=Path(__file__).resolve().parents[1]/"runtime"/"wheels"
    sys.path[:0]=[str(w) for w in sorted(wheels.glob("*.whl"))]
    from openpyxl import Workbook,load_workbook
from openpyxl.styles import Alignment,Font,PatternFill
from openpyxl.utils import column_index_from_string,get_column_letter
from materials import require,source


def meaningful(v):
    return v is not None and str(v).strip() not in ("","待评价","待评分","待复核")


def read_single(stream,items,plan,gaps):
    book=load_workbook(stream,read_only=True,data_only=True)
    try:
        names=book.sheetnames
        if not {"逐题结果","汇总"}.issubset(names):
            raise ValueError("单视频 scores.xlsx 应含逐题结果和汇总；如果是双语来源表，请使用 tables 映射")
        for name in ("汇总","逐题结果"):
            rows=book[name].values
            require(sum(1 for row in rows if any(meaningful(v) for v in row))>=2,f"{name} 未找到实质记录")
        rows=iter(book["逐题结果"].values)
        required=[("请求模型","模型","模型名称"),("轮次","轮数"),("作答实例","实例编号","作答项编号","实例ID","题号")]
        for header in rows:
            pos=[next((header.index(v) for v in names if v in header),None) for names in required]
            if None not in pos:
                break
        else:
            gaps.append("单视频评分表的实例列需确认映射，已保留原表")
            return
        found=set()
        for row in rows:
            model,rnd,ident=(row[j] for j in pos)
            match = re.fullmatch(r"round-(\d+)", str(rnd))
            if match:
                rnd = int(match[1])
            if not any(meaningful(v) for v in (model,rnd,ident)):
                continue
            require(ident in items and (model,rnd,ident) not in found,f"评分表实例不匹配或重复 {model}/{rnd}/{ident}")
            found.add((model,rnd,ident))
        require(found,"逐题结果只有表头")
        for model,rnd in plan:
            for ident in items:
                if (model,rnd,ident) not in found:
                    gaps.append(f"{model}/round-{rnd:02d}/{ident} 缺来源评分行")
    finally:
        book.close()
        stream.seek(0)


def put(sheet,row):
    sheet.append(row)
    for cell in sheet[sheet.max_row]:
        if isinstance(cell.value,str):
            cell.data_type="s"


def reshape(base,tables,items,plan,gaps):
    book=Workbook()
    top=book.active
    top.title="汇总"
    detail=book.create_sheet("逐题结果")
    put(top,["请求模型","轮次","应有实例","来源记录","有判定项","正确项","本轮是否全对","来源备注"])
    put(detail,["请求模型","轮次","题号","作答实例","截止秒","来源判定","来源得分","证据评价","来源判分理由","模型原回答","英文题干","英文参考答案","原父题判定","关键遗漏","矛盾","服务端标识","原表位置","来源备注"])
    known={(q["question_id"],a.get("query_time_sec")):i for i,(q,a) in items.items()}
    require(len(known)==len(items),"源表须按实例 ID 显式映射：当前题号和时点不能唯一识别实例")
    records={}
    for t in tables:
        model=t["model"]; count=0
        with source(base,t["source"]) as src:
            original=load_workbook(src,read_only=True,data_only=True)
            try:
                for idx,r in enumerate(original[t["sheet"]].values,1):
                    if len(r)<3 or type(r[2])!=int or r[0] is None:
                        continue
                    require(len(r)>=12 and (r[0],r[3]) in known,f"{t['sheet']} 第 {idx} 行题号或时点无法对应当前视频")
                    ident=known[r[0],r[3]]
                    q,a=items[ident]
                    key=(model,r[2],ident)
                    require(key not in records and r[5]==q["question_text"] and r[7]==a["answer_text"],f"重复记录或题干金标不匹配 {key}")
                    require(meaningful(r[8]),f"原回答为空 {key}")
                    def value(column):
                        if not column:
                            return None
                        j=column_index_from_string(column)-1
                        return r[j] if j<len(r) else None
                    score=value(t.get("score_column"))
                    if score is None and t.get("binary_from_verdict") and r[9] in ("正确","错误"):
                        score=int(r[9]=="正确")
                    evidence=value(t.get("evidence_column"))
                    note=t.get("note","来源表判分")
                    for label,v in [("判定",r[9]),("得分",score),("证据评价",evidence),("理由",r[11])]:
                        if not meaningful(v):
                            gaps.append(f"{model}/round-{r[2]:02d}/{ident} 的来源表缺{label}")
                    records[key]=r[9]
                    put(detail,[model,r[2],r[0],ident,r[3],r[9],score,evidence,r[11],r[8],r[5],r[7],r[10],
                                r[12] if len(r)>12 else None,r[13] if len(r)>13 else None,r[15] if len(r)>15 else None,
                                f"{t['source'].split('::')[-1].replace(chr(92),'/').split('/')[-1]} / {t['sheet']} / {idx}",note])
                    count+=1
            finally:
                original.close()
        require(count,f"表 {t['sheet']} 没有匹配当前双语来源表布局的作答记录")
    for model,rnd in sorted({(m,r) for m,r,_ in records}|set(plan)):
        found={i:v for (m,r,i),v in records.items() if (m,r)==(model,rnd)}
        for i in items.keys()-found.keys():
            gaps.append(f"{model}/round-{rnd:02d}/{i} 缺来源评分行")
        values=list(found.values())
        correct=values.count("正确")
        full="否" if "错误" in values else "是" if correct==len(items) else "待确认"
        put(top,[model,rnd,len(items),len(values),sum(meaningful(v) for v in values),correct,full,"按来源表实例判定汇总"])
    for sheet,widths in [(top,[22,10,15,15,15,13,20,36]),(detail,[20,9,13,18,13,16,13,18,55,68,65,65,18,36,36,30,44,35])]:
        sheet.freeze_panes="C2"
        sheet.auto_filter.ref=sheet.dimensions
        for j,width in enumerate(widths,1):
            sheet.column_dimensions[get_column_letter(j)].width=width
        for cell in sheet[1]:
            cell.font=Font(bold=True,color="FFFFFF")
            cell.fill=PatternFill("solid",fgColor="214C5A")
        if sheet==detail:
            for row in sheet.iter_rows(min_row=2):
                sheet.row_dimensions[row[0].row].height=85
                for cell in row:
                    cell.alignment=Alignment(wrap_text=True,vertical="top")
    out=BytesIO()
    book.save(out)
    out.seek(0)
    return out

