"""Arrange supplied artifacts into one VideoQA case; print a machine-readable packing receipt."""
import argparse
from contextlib import ExitStack
from datetime import date,datetime
import hashlib
import json
import os
from pathlib import Path
import shutil
import sys
import tempfile
from zipfile import BadZipFile,ZIP_DEFLATED,ZIP_STORED,ZipFile

from materials import component,digest,items_for,require,source
from delivery_rules import archive_key,log_kind,platform_result
from sop_audit import inspect_case,label
from scores import read_single,reshape


def emit(data):
    print(json.dumps(data,ensure_ascii=False,indent=2))


def add_stream(z,name,stream):
    with z.open(name,"w",force_zip64=True) as target:
        shutil.copyfileobj(stream,target)


def publish(new,target):
    # Exclusive creation works on NTFS, FAT and network shares. Never truncate a source.
    with target.open("xb") as dst:
        try:
            with new.open("rb") as src:
                shutil.copyfileobj(src,dst)
        except BaseException:
            dst.close()
            target.unlink()
            raise


def assemble(args):
    base=args.manifest.resolve().parent
    m=json.loads(args.manifest.read_text(encoding="utf-8-sig"))
    issues=[]
    receipt={"video_title":m["title"],"missing":issues,"status":"待补件"}
    if not m.get("inner"):
        issues.append("缺指定工具导出的最终内层题包 ZIP；需要最终视频与题目才能导出")
        emit(receipt)
        return 2
    groups={}
    directories=set()
    for spec in m.get("rounds",[]):
        model=component(spec["model"])
        folder=component(spec["folder"])
        rnd=spec["round"]
        require(type(rnd) is int and rnd>0,"轮次必须是正整数")
        key=(model,rnd)
        destination=(folder.casefold(),rnd)
        require(key not in groups and destination not in directories,"模型轮次或输出目录重复")
        groups[key]=spec
        directories.add(destination)
    if not groups:
        issues.append("应交的模型目录和轮次尚未指定，无法清点调用记录")
    with ExitStack() as stack:
        inp=stack.enter_context(source(base,m["inner"]))
        with ZipFile(inp) as z:
            require(sorted(z.namelist())==["questions.json","video.mp4"] and z.getinfo("video.mp4").file_size>0
                    and z.testzip() is None,"内包须含非空原片及 questions.json，并能通过 ZIP 完整性检查")
            raw=z.read("questions.json")
            doc=json.loads(raw)
        vid=component(doc["video_id"])
        items=items_for(doc)
        input_hash=digest(inp)
        key_name=archive_key(doc,m.get("archive_key"))
        prefix=f"rollout/{key_name}/"
        receipt.update(video_id=vid,archive_key=key_name,instances=len(items),inner_sha256=input_hash)
        report=platform_result(base,m,input_hash,len(items))
        receipt["platform_test"]="通过"
        if m.get("score_cache_repaired"):
            receipt["score_cache_repaired"]=True
        kinds={}
        sheet=None
        require(not(m.get("scores") and m.get("tables")),"同一视频请选择单视频成表或原表拆分")
        if m.get("scores"):
            sheet=stack.enter_context(source(base,m["scores"]))
            read_single(sheet,items,groups,issues)
        elif m.get("tables"):
            sheet=stack.enter_context(reshape(base,m["tables"],items,groups,issues))
        else:
            issues.append("缺本视频的实测评分表")
        logs=[]
        for (model,rnd),spec in groups.items():
            mapping=spec.get("files",{})
            require(isinstance(mapping,dict) and not (mapping.keys()-items.keys()),f"{model} 第 {rnd} 轮有未匹配实例")
            standard={}
            if spec.get("directory"):
                directory=base/spec["directory"]
                require(directory.is_dir(),f"找不到日志目录 {directory}")
                for p in directory.iterdir():
                    if p.is_file() and p.name.endswith((".request.json",".response.json")):
                        i,side,_=p.name.rsplit(".",2)
                        require(i in items,f"{p.name} 与本视频实例不符；请核实来源并使用 files 映射")
                        standard[i,side]=str(p)
            for i in items:
                pair={}
                names=mapping.get(i,{})
                require(isinstance(names,dict) and not(names.keys()-{"request","response"}),"files 键应为 request 或 response")
                for side in ("request","response"):
                    ref=names.get(side)
                    if ref and (i,side) in standard:
                        require(str((base/ref).resolve())==str(Path(standard[i,side]).resolve()),f"相同实例有冲突来源 {model}/{rnd}/{i}/{side}")
                    ref=ref or standard.get((i,side))
                    if ref:
                        pair[side]=ref
                if len(pair)==2:
                    rejected = []
                    for side,ref in pair.items():
                        with source(base, ref) as raw_log:
                            record = json.load(raw_log)
                        kind=log_kind(record,side)
                        if kind is None:
                            rejected.append(side)
                        elif side=="request":
                            request_kind=kind
                    if rejected:
                        issues.append(f"{model}/round-{rnd:02d}/{i} 缺合格原件 " + "/".join(rejected))
                    else:
                        kinds[request_kind]=kinds.get(request_kind,0)+1
                        for side,ref in pair.items():
                            logs.append((prefix+f"{spec['folder']}/round-{rnd:02d}/{i}.{side}.json",ref))
                else:
                    issues.append(f"{model}/round-{rnd:02d}/{i} 缺 "+"/".join(x for x in ("request","response") if x not in pair))
        receipt["paired_calls"]=len(logs)//2
        receipt["request_types"]=kinds
        if issues and not args.partial and not (m.get("existing_materials") and sheet is not None and logs):
            emit(receipt)
            return 2
        when=m.get("date") or date.today().strftime("%Y%m%d")
        require(len(when)==8 and datetime.strptime(when,"%Y%m%d").strftime("%Y%m%d")==when,"日期须为 YYYYMMDD")
        short=component(m["title"]);vendor=component(m.get("supplier", os.environ.get("VQA_SUPPLIER","Supplier")))
        args.out.mkdir(parents=True,exist_ok=True)
        dest=args.out/f"{vendor}_{short}_{when}.zip"
        if m.get("naming","group")=="group":
            category=component(label(doc["video_category"]))
            title=component(label(doc["video_title"]))
            dest=args.out/f"{category}_{title}_{when[-4:]}.zip"
        require(not dest.exists(),f"输出文件已存在，请改用新的输出目录 {dest}")
        temp=Path(stack.enter_context(tempfile.TemporaryDirectory(dir=args.out)))/"case.zip"
        inner_name=key_name+"_VideoQA.zip"
        original_hashes={inner_name:input_hash,prefix+"questions.json":hashlib.sha256(raw).hexdigest()}
        with ZipFile(temp,"w",compression=ZIP_STORED) as bundle:
            add_stream(bundle,inner_name,inp)
            bundle.writestr(prefix+"questions.json",raw)
            if report is not None:
                original_hashes["qc-report.md"]=hashlib.sha256(report).hexdigest()
                bundle.writestr("qc-report.md",report)
            if sheet is not None:
                original_hashes[prefix+"scores.xlsx"]=digest(sheet)
                add_stream(bundle,prefix+"scores.xlsx",sheet)
            for dst,ref in logs:
                with source(base,ref) as f:
                    obj=json.load(f)
                    require(log_kind(obj,dst.rsplit(".",2)[1]), f"调用记录无效 {ref}")
                    original_hashes[dst]=digest(f)
                    add_stream(bundle,dst,f)
        with ZipFile(temp) as final:
            require(set(final.namelist())==set(original_hashes) and all(e.file_size>0 for e in final.infolist()),"成品目录或文件大小异常")
            for key,expected in original_hashes.items():
                with final.open(key) as f:
                    require(digest(f)==expected,f"成品字节与所选原件不一致 {key}")
        # Inspect the actual deliverable before publication, including reports mapped from ZIP members.
        report_dir=temp.parent/"audit-reports"
        report_dir.mkdir()
        (report_dir/"qc-report.md").write_bytes(report)
        with source(base,m["result"]) as f:
            (report_dir/"qc-result.json").write_bytes(f.read())
        verdict=inspect_case(temp,report_dir,filename=dest.name,manual=(base/m["manual"] if m.get("manual") else None),required_models=m.get("required_models"))
        receipt.update(verdict)
        if verdict["case_acceptance"]!="通过" and not args.partial:
            receipt["status"]="整包验收未通过"
            emit(receipt)
            return 3
        publish(temp,dest)
        receipt.update(status="正式交付" if verdict["case_acceptance"]=="通过" else "复核副本",output=str(dest.resolve()))
        emit(receipt)
        return 0


if __name__=="__main__":
    cli=argparse.ArgumentParser(description=__doc__)
    cli.add_argument("manifest",type=Path,help="单视频输入映射 JSON")
    cli.add_argument("out",type=Path,help="新包的输出目录")
    cli.add_argument("--partial",action="store_true",help="输出已到件材料，同时列明缺件")
    a=cli.parse_args()
    try:
        sys.exit(assemble(a))
    except (ValueError,OSError,KeyError,TypeError,AttributeError,BadZipFile) as exc:
        cli.exit(2,f"整理未完成：{exc}\n")

