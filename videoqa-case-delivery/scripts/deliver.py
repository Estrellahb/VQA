"""Prepare one ZIP for pi or package an audited video using its matching rollout records."""
import argparse
from collections import defaultdict
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory
from zipfile import ZipFile, BadZipFile

from materials import component, require
from check_export import check_export
from format_case import assemble

SCRIPTS=Path(__file__).resolve().parent
PI=SCRIPTS.parent/"runtime/pi-1.6.12/scripts/tapflow.py"


def one(names, description):
    require(len(names)==1,f"{description} 匹配到 {len(names)} 项。请按视频版本显式映射。")
    return names[0]


def materialize(archive, override, target, sources=None):
    if override:
        shutil.copyfile(override,target)
        return
    with ZipFile(archive) as z:
        files=[n for n in z.namelist() if not n.endswith("/")]
        if sorted(files)==["questions.json","video.mp4"]:
            shutil.copyfile(archive,target)
            return
        embedded=[n for n in files if re.search(r"_VideoQA(?:_[^/]*)?\.zip$",n,re.I)]
        if embedded:
            with z.open(one(embedded,"内层题包")) as a,target.open("xb") as b:
                shutil.copyfileobj(a,b)
            return
        videos=[n for n in files if n.rsplit("/",1)[-1]=="video.mp4"]
        with TemporaryDirectory(dir=target.parent) as td:
            root=Path(td)
            if not videos and sources and "records/plan.json" in files:
                from find_media import resolve_media
                raw,origin=resolve_media(archive,sources,root/"video.mp4")
                (root/"questions.json").write_bytes(raw)
                print("已核对原片 "+origin,file=sys.stderr)
            else:
                require(videos,"输入中无原片。用 --sources 给出已有素材目录，或用 --inner 指明同版内包。")
                n=one(videos,"原片"); q=n[:-len("video.mp4")]+"questions.json"
                require(files.count(q)==1,"需要与原片对应的英文 questions.json")
                for member,out in [(n,root/"video.mp4"),(q,root/"questions.json")]:
                    with z.open(member) as a,out.open("wb") as b: shutil.copyfileobj(a,b)
            subprocess.run([os.environ.get("VIDEOQA_NODE","node"),str(SCRIPTS/"export.cjs"),
                str(root/"video.mp4"),str(root/"questions.json"),str(target)],check=True)
            check_export(root/"video.mp4",root/"questions.json",target)


def read_card(inner):
    with ZipFile(inner) as z:
        require(sorted(z.namelist())==["questions.json","video.mp4"] and z.getinfo("video.mp4").file_size>0 and z.testzip() is None,"最终内包应为有效两文件 ZIP")
        return json.loads(z.read("questions.json"))


def verify_source(archive,inner,card,external_inner,allow_caption_mux=False):
    with ZipFile(archive) as z:
        names=z.namelist()
        require(len(names)==len(set(names)),"输入 ZIP 有重名成员")
        cards=[n for n in names if re.search(r"(?:^|/)rollout/[^/]+/questions\.json$",n)]
        if cards:
            require(json.loads(z.read(one(cards,"rollout 题卡")))==card,
                    "输入实测题卡与最终题卡不一致。核清变更字段及受影响评分后走显式映射。")
        if "records/plan.json" in names:
            plan=json.loads(z.read("records/plan.json"))
            with ZipFile(inner) as zi,zi.open("video.mp4") as f:
                vid_ok=allow_caption_mux or plan.get("video_sha256")==hashlib.file_digest(f,"sha256").hexdigest()
                require(vid_ok and
                        plan.get("video_id")==card["video_id"] and cards,"实测计划与视频或题库不符")
        elif external_inner:
            nested=[n for n in names if re.search(r"_VideoQA(?:_[^/]*)?\.zip$",n,re.I)]
            media=[n for n in names if n.rsplit("/",1)[-1]=="video.mp4"]
            with ZipFile(inner) as zi,zi.open("video.mp4") as f:
                expected=hashlib.file_digest(f,"sha256").hexdigest()
            if nested:
                with z.open(one(nested,"来源内包")) as f,ZipFile(f) as original,original.open("video.mp4") as video:
                    vid_ok=allow_caption_mux or hashlib.file_digest(video,"sha256").hexdigest()==expected
                    require(vid_ok and
                            json.loads(original.read("questions.json"))==card,"指定内包与来源内包不一致")
            elif media:
                path=one(media,"来源视频")
                with z.open(path) as video:
                    vid_ok=allow_caption_mux or hashlib.file_digest(video,"sha256").hexdigest()==expected
                    require(vid_ok and
                            json.loads(z.read(path[:-9]+"questions.json"))==card,"指定内包与原片或题卡不一致")
            else:
                require(False,"无法从来源核对视频；请提供同源实测计划或经核验的显式映射")
        return cards


def infer_map(args,inner,card,cards):
    require(cards,"输入只有题包。请从已有材料匹配本视频的 scores.xlsx 和日志，按 references/input-mapping.md 整理。")
    ref=str(args.input.resolve())+"::"
    prefix=cards[0].rsplit("/",1)[0]+"/"
    archive_name=prefix.rstrip("/").split("/")[-1]
    existing_key=archive_name if re.fullmatch(r"[A-Za-z0-9_-]*[A-Za-z][A-Za-z0-9_-]*",archive_name) else None
    folder_to_files=defaultdict(dict)
    scores=str(args.scores.resolve()) if args.scores else ref+prefix+"scores.xlsx"
    repaired=False
    with ZipFile(args.input) as z:
        names=z.namelist()
        require(prefix+"scores.xlsx" in names or args.scores,"缺与最终题库对应的 scores.xlsx")
        if not args.scores and prefix+"scores_input.csv" in names:
            from gemini_sheet import repair
            candidate=inner.parent/"scores-cache-corrected.xlsx"
            repaired=repair(z.read(prefix+"scores.xlsx"),z.read(prefix+"scores_input.csv"),candidate)
            if repaired: scores=str(candidate.resolve())
        for n in names:
            if not n.startswith(prefix) or not n.endswith((".request.json",".response.json")): continue
            match=re.fullmatch(r"([^/]+)/round-(\d+)/([^/]+)\.(request|response)\.json",n[len(prefix):])
            require(match,"模型日志路径需显式映射："+n)
            model,rnd,i,side=match.groups()
            sides=folder_to_files[model,int(rnd)].setdefault(i,{})
            require(side not in sides,"实例日志来源重复："+n)
            sides[side]=ref+n
    title=args.title
    if not title:
        old=re.fullmatch(r"(?:Supplier|[^_]+)_(.+?)_(?:(?:交付包|完整case格式示例|交接待补件)_)?\d{8}",args.input.stem)
        title=old[1] if old else re.sub(r'[<>:"/\\|?*]', " ",card.get("video_title","")).strip()
        require(title and not re.search(r'[<>:"/\\|?*]',title),"请用 --title 指定适合文件名的中文视频短名")
    return dict(title=component(title),supplier=args.supplier,date=args.date,
        archive_key=args.archive_key or existing_key,inner=str(inner.resolve()),existing_materials=True,
        report=str((args.reports/"qc-report.md").resolve()),result=str((args.reports/"qc-result.json").resolve()),
        scores=scores,score_cache_repaired=repaired,
        rounds=[dict(model=m,folder=m,round=n,files=files) for (m,n),files in sorted(folder_to_files.items())])


def main():
    cli=argparse.ArgumentParser(description=__doc__)
    commands=cli.add_subparsers(dest="mode",required=True)
    audit=commands.add_parser("audit",help="只读整包 SOP 验收，输出分项与逐轮回执")
    audit.add_argument("input",type=Path)
    audit.add_argument("--reports",required=True,type=Path)
    audit.add_argument("--manual",type=Path)
    audit.add_argument("--required-models",help="必需达标模型（逗号分隔，默认 gemini-4-argon,gemini-4-neon；填 all 恢复三模型）")
    prep=commands.add_parser("prepare");pack=commands.add_parser("pack")
    for c in (prep,pack):
        c.add_argument("input",type=Path)
        c.add_argument("--inner",type=Path,help="已核对的最终内包 ZIP")
        c.add_argument("--allow-caption-mux",action="store_true",help="允许内包 video.mp4 在无损封装 mov_text 英文字幕轨后与原计划 SHA-256 不同（须在 --manual 中披露前后 SHA-256）")
    prep.add_argument("run",type=Path,help="本次专用的新工作目录")
    prep.add_argument("--sources",type=Path,help="在此素材目录按实测 plan 中的原片 SHA-256 搜索")
    pack.add_argument("out",type=Path);pack.add_argument("--reports",type=Path,required=True)
    pack.add_argument("--archive-key");pack.add_argument("--title");pack.add_argument("--supplier",default=os.environ.get("VQA_SUPPLIER","Supplier"))
    pack.add_argument("--scores",type=Path);pack.add_argument("--date")
    pack.add_argument("--manual",type=Path,help="独立审核方核对的同版人工证据 JSON")
    pack.add_argument("--required-models",help="必需达标模型（逗号分隔，默认 gemini-4-argon,gemini-4-neon；填 all 恢复三模型）")
    pack.add_argument("--partial",action="store_true",help="生成待复核副本，保留真实验收结论")
    pack.add_argument("--naming",choices=["group","supplier"],default="group")
    a=cli.parse_args()
    if a.mode=="audit":
        from sop_audit import inspect_case
        try:
            result=inspect_case(a.input,a.reports,manual=a.manual,required_models=a.required_models)
        except (KeyError,ValueError,OSError,BadZipFile) as exc:
            result={"case_acceptance":"整改","platform_test":"未核定","checks":[{"item":"包结构、表或审核材料","status":"整改","detail":str(exc)}]}
        print(json.dumps(result,ensure_ascii=False,indent=2))
        return 0 if result["case_acceptance"]=="通过" else 3
    if a.mode=="prepare":
        a.run.mkdir(parents=True,exist_ok=False)
        inner=a.run/"final.zip"
        materialize(a.input,a.inner,inner,a.sources)
        verify_source(a.input,inner,read_card(inner),a.inner is not None,allow_caption_mux=a.allow_caption_mux)
        return subprocess.run([sys.executable,"-B",str(PI),"prepare",str(inner.resolve()),
            "--work",str((a.run/"work").resolve()),"--reports",str((a.run/"reports").resolve())]).returncode
    with TemporaryDirectory() as td:
        inner=Path(td)/"final.zip"
        materialize(a.input,a.inner,inner)
        card=read_card(inner);cards=verify_source(a.input,inner,card,a.inner is not None,allow_caption_mux=a.allow_caption_mux)
        config=infer_map(a,inner,card,cards)
        config["naming"]=a.naming
        if a.manual: config["manual"]=str(a.manual.resolve())
        if a.required_models: config["required_models"]=a.required_models
        m=Path(td)/"map.json"
        m.write_text(json.dumps(config,ensure_ascii=False),"utf-8")
        return assemble(argparse.Namespace(manifest=m,out=a.out,partial=a.partial))


if __name__=="__main__":
    try:
        sys.exit(main())
    except (ValueError,OSError,KeyError,TypeError,BadZipFile,subprocess.CalledProcessError) as exc:
        sys.exit(f"整理未完成：{exc}")
