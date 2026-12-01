"""Build one case from the final export, its QC report and explicitly mapped model records."""
import argparse
import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
from collections import Counter, defaultdict
from pathlib import Path
from zipfile import ZipFile, ZIP_DEFLATED, ZIP_STORED

from openpyxl import load_workbook

def require(condition, message):
    if not condition:
        raise ValueError(message)

def component(value):
    require(isinstance(value,str) and re.fullmatch(r"[A-Za-z0-9_-][A-Za-z0-9_.-]*",value)
            and not value.endswith(".") and value.split(".")[0].upper() not in
            {"CON","PRN","AUX","NUL",*(f"COM{i}" for i in range(1,10)),*(f"LPT{i}" for i in range(1,10))},
            f"编号不适合作为交付文件名：{value!r}")
    return value

def catalog(q):
    rows = {}
    ids = set()
    for item in q["questions"] + [turn for group in q["dialogues"] for turn in group]:
        for inst in item.get("instances",[item]):
            name = component(inst.get("instance_id",item["question_id"]))
            key = (item["question_id"],inst.get("query_time_sec"))
            require(key not in rows and name.casefold() not in ids,"重复题号、时点或实例文件名")
            ids.add(name.casefold())
            rows[key] = (name,item,inst)
    return rows

def source_rows(path,sheet,questions,rounds):
    result = {}
    parents = defaultdict(list)
    wb = load_workbook(path, read_only=True, data_only=True)
    try:
        it = enumerate(wb[sheet].values,1)
        headers = next((row for _,row in it if "题号" in row and "实例判定" in row),None)
        require(headers is not None,f"{sheet} 缺少逐实例表头")
        answer_headers = [s for s in headers if s and "原答案" in str(s)]
        require(len(answer_headers)==1,f"{sheet} 需要一列模型原答案")
        for n,row in it:
            d = dict(zip(headers,row))
            if not d.get("题号"):continue
            rnd = d["轮次"]
            require(rnd in rounds,f"{sheet} 第 {n} 行的轮次未在配置中声明")
            key = (d["题号"],d["提问时点（秒）"])
            require(key in questions,f"{sheet} 第 {n} 行的题号或时点与题库不符")
            name,item,inst = questions[key]
            require(item["question_text"].strip()==d["英文题干"].strip() and inst["answer_text"].strip()==d["英文参考答案"].strip(),f"{name} 题干或参考答案版本不符")
            require((rnd,name) not in result,"同一轮重复实例 "+name)
            verdict = d["实例判定"]
            require(verdict in ("正确","错误","待复核","待评","待评分"),f"{name} 未识别的实例判定 {verdict}")
            answer = d[answer_headers[0]]
            require(isinstance(answer,str) and answer.strip(),f"{name} 原答案为空，不能还原响应")
            result[rnd,name] = dict(answer=answer,grade=verdict,why=d.get("自动判分理由（英文）"),version=d.get("服务端返回标识"),evaluation=d.get("证据评价"),row=n)
            parents[rnd,key[0]].append((verdict,d.get("本题本轮判定")))
        for (_,qid),group in parents.items():
            if len(group)==sum(k[0]==qid for k in questions) and all(v in ("正确","错误") for v,_ in group):
                expected="正确" if all(v=="正确" for v,_ in group) else "错误"
                require(all(v in (None,expected) for _,v in group),f"{qid} 父题评分与实例判定冲突")
    finally:wb.close()
    return result

def raw_pair(folder,name,model,prompt,grade):
    paths=[folder/(name+"."+ext+".json") for ext in ("request","response")]
    missing = [side for path, side in zip(paths, ("请求", "响应")) if not path.is_file()]
    if missing:
        return None, ["缺原始" + side for side in missing]
    payloads=[p.read_bytes() for p in paths]
    req,res=map(json.loads,payloads)
    require(req.get("model")==model and isinstance(req.get("contents"),list) and res.get("candidates"),f"原始日志模型或结构不符：{name}")
    if any("_provenance" in obj or "[VIDEO_BASE64_OMITTED]" in str(obj) for obj in (req, res)) or str(res.get("responseId","")).upper().startswith("SIMULATED"):
        return None, ["所给日志含还原标记、模拟标记或媒体占位，需补原始请求与响应"]
    user_turns=[c for c in req["contents"] if c.get("role","user")=="user"]
    text=" ".join(part.get("text","") for part in user_turns[-1].get("parts",[])) if user_turns else ""
    require(" ".join(prompt.split()) in " ".join(text.split()),f"原始请求与当前题面不符：{name}")
    if grade:
        result="".join(part.get("text","") for part in res["candidates"][0].get("content",{}).get("parts",[]) if not part.get("thought"))
        try:
            parsed=json.loads(result)
            answer=parsed.get("answer",result) if isinstance(parsed,dict) else result
        except ValueError:
            answer=result
        require(isinstance(answer,str) and " ".join(answer.split())==" ".join(grade["answer"].split()),f"原始响应与评分表答案不一致，请核对版本与轮次：{name}")
    return payloads, []

def make(config,out):
    cfg=json.loads(config.read_bytes()); resolve=lambda field:(config.parent/field).resolve()
    archive=resolve(cfg["export"])
    with archive.open("rb") as f: digest=hashlib.file_digest(f,"sha256").hexdigest()
    md=None
    status="尚缺该最终 ZIP 的平台质检报告"
    if cfg.get("reports"):
        reports=resolve(cfg["reports"])
        report=json.loads((reports/"qc-result.json").read_bytes()); md=(reports/"qc-report.md").read_bytes()
        require(report.get("inputFingerprint")==digest and report.get("inputVersion")==digest and digest.encode() in md,"质检报告与最终 ZIP 指纹不符")
        status={"passed":"平台质检通过","not_passed":"平台质检退修","unknown":"平台质检技术未完成"}[report["outcome"]]
    ready=md is not None and report["outcome"]=="passed" and report["checkStatus"]=="complete"
    with ZipFile(archive) as z:
        require(sorted(z.namelist())==["questions.json","video.mp4"] and z.testzip() is None,"内层 ZIP 结构或 CRC 异常")
        qbytes=z.read("questions.json")
    q=json.loads(qbytes); vid=component(q["video_id"]); questions=catalog(q)
    if ready:require(len(questions)==report["answerableInstanceCount"],"题库实例数与报告不一致")
    require(cfg["models"],"请列出本项目要求的模型与轮次")
    ids=[component(m["id"]).casefold() for m in cfg["models"]]
    require(len(set(ids))==len(ids),"重复模型目录")
    out.mkdir(parents=True,exist_ok=True)
    gapfile=out/(vid+"_缺件清单.txt")
    require(not gapfile.exists(),"请选择空输出位置")
    prefix=f"rollout/{vid}/"; score_rows=[]; gaps=[]; counts=Counter()
    with tempfile.TemporaryDirectory(dir=out) as tmp:
        t=Path(tmp); built=t/"case.zip"
        with ZipFile(built,"w",compression=ZIP_DEFLATED) as case:
            case.write(archive,vid+"_VideoQA.zip",compress_type=ZIP_STORED)
            if md is not None:case.writestr("qc-report.md",md)
            case.writestr(prefix+"questions.json",qbytes)
            for spec in cfg["models"]:
                model=spec["id"]; rounds=spec["rounds"]
                require(rounds and all(type(i)==int and i>0 for i in rounds) and len(set(rounds))==len(rounds),"轮次必须为不同的正整数")
                records={}; book=None
                if spec.get("workbook"):
                    book=resolve(spec["workbook"]); records=source_rows(book,spec["sheet"],questions,rounds)
                for rnd in rounds:
                    rd=f"round-{rnd:02}"; directory=f"{prefix}{model}/{rd}/"
                    case.writestr(directory,b"")
                    for key,(name,item,inst) in questions.items():
                        grade=records.get((rnd,name),{})
                        if spec.get("raw_dir"):
                            pair, needs = raw_pair(resolve(spec["raw_dir"])/rd, name, model, item["question_text"], grade)
                        else:
                            pair, needs = None, ["缺原始请求", "缺原始响应"]
                        if pair:
                            counts["original"] += 1
                            for ext, payload in zip(("request", "response"), pair):
                                case.writestr(directory + name + "." + ext + ".json", payload)
                        elif grade:
                            counts["sheet_only"] += 1
                        else:
                            counts["missing"] += 1
                        verdict=grade.get("grade","待补")
                        points={"正确":1,"错误":0}.get(verdict)
                        score_rows.append([model,rd,name,verdict,points,grade.get("evaluation"),grade.get("why"), grade.get("answer")])
                        if points is None:needs.append("实例判分及理由")
                        elif not grade.get("why"):needs.append("判分理由")
                        if cfg.get("require_evidence_grade") and not grade.get("evaluation"):needs.append("独立证据评价")
                        if needs:gaps.append(f"{model} / {rd} / {name}　"+"、".join(needs))
            inputs={"title":q["video_title"],"questions":len({key[0] for key in questions}),"instances":len(questions),"rows":score_rows}
            (t/"scores.json").write_text(json.dumps(inputs,ensure_ascii=False),encoding="utf8")
            subprocess.run([os.environ.get("VIDEOQA_NODE","node"),str(Path(__file__).with_name("scores.cjs")),str(t/"scores.json"),str(t/"scores.xlsx")],check=True)
            wb=load_workbook(t/"scores.xlsx",read_only=True,data_only=True)
            try:
                require(wb.sheetnames==["汇总","逐题结果"],"评分表结构错误")
                actual=list(wb.worksheets[1].values)[6:]
                require([tuple(r) for r in score_rows]==[tuple(r[:8]) for r in actual],"评分明细导出偏差")
                for summary in list(wb.worksheets[0].values)[6:]:
                    values=[r[4] for r in score_rows if tuple(r[:2])==tuple(summary[:2]) and r[4] is not None]
                    require(summary[3:5]==(sum(values),len(values)),"汇总分数或分母有误")
            finally:wb.close()
            case.write(t/"scores.xlsx",prefix+"scores.xlsx")
        with ZipFile(built) as z:
            require(z.testzip() is None,"外层 ZIP CRC 异常")
            require(z.read(prefix+"questions.json")==qbytes,"外层题库与内层不一致")
            require(sum(k.endswith(".response.json") for k in z.namelist())==counts["original"],"响应数量不符")
            for k in z.namelist():
                if k.endswith(".request.json"):
                    json.loads(z.read(k))
                    json.loads(z.read(k[:-len("request.json")]+"response.json"))
            with z.open(vid+"_VideoQA.zip") as f:require(hashlib.file_digest(f,"sha256").hexdigest()==digest,"归档版本不同")
        text=(f"{vid} 交付核对\n指定导出包 SHA-256　{digest}\n{status}，{len(questions)} 个作答实例。\n"
              f"模型记录共 {len(score_rows)} 项，原始日志 {counts['original']} 对，仅有评分表作答 {counts['sheet_only']} 项，无原始日志或评分表作答 {counts['missing']} 项。\n\n"
              +"\n".join(gaps or ["逐实例核对未发现待补项。"])+"\n"+"\n".join(cfg.get("other_confirmed_gaps",[]))+"\n")
        (t/"gaps.txt").write_text(text,encoding="utf-8-sig")
        complete = ready and not gaps and not cfg.get("other_confirmed_gaps")
        final = out / (vid + ("_case.zip" if complete else "_交接待补或修订_case.zip"))
        require(not final.exists(), "目标已存在，请选新的输出位置")
        os.replace(built, final)
        os.replace(t/"gaps.txt", gapfile)
    print(final)
if __name__=="__main__":
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("config",type=Path);parser.add_argument("out",type=Path)
    args=parser.parse_args()
    make(args.config.resolve(),args.out.resolve())
