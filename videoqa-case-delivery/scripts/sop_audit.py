"""Independent checks of the video-level SOP against delivered bytes."""
from collections import Counter, defaultdict
from datetime import datetime
from hashlib import sha256, file_digest
from io import BytesIO
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
from tempfile import TemporaryDirectory
from zipfile import ZipFile

from delivery_rules import log_kind, platform_result
from materials import items_for, require
from scores import load_workbook

MODELS = ["gemini-4-"+n for n in ("argon","carbon","neon")] + ["claude-opus-5-5"]
GEMINI_CORE_MODELS = ("gemini-4-argon", "gemini-4-neon")
DEFAULT_REQUIRED_MODELS = ["gemini-4-argon", "gemini-4-neon"]
MODEL = ("请求模型","模型","模型名称")


def resolve_required_models(spec=None, observed_models=None):
    raw = spec if spec is not None else os.environ.get("VIDEOQA_REQUIRED_MODELS", "").strip()
    obs = set(observed_models or ())
    if not raw:
        if "claude-opus-5-5" in obs:
            gem = [m for m in GEMINI_CORE_MODELS if m in obs]
            if gem:
                return gem + ["claude-opus-5-5"]
            if not any(m.startswith("gemini-4-") for m in obs):
                return ["claude-opus-5-5"]
        return list(DEFAULT_REQUIRED_MODELS)
    if isinstance(raw, str):
        token = raw.strip().lower()
        if token == "all":
            return list(MODELS)
        if token in ("opus+gemini", "gemini+opus"):
            gem = [m for m in GEMINI_CORE_MODELS if m in obs]
            require(bool(gem), "缺少必需的 Gemini 4 模型轨迹（至少需包含 gemini-4-neon 或 gemini-4-argon 其一）")
            return gem + ["claude-opus-5-5"]
        items = [x.strip() for x in raw.split(",") if x.strip()]
    else:
        items = [str(x).strip() for x in raw if str(x).strip()]
    require(items and all(m in MODELS for m in items), f"无效的必需模型配置：{raw}")
    return list(dict.fromkeys(items))


def _resolve_ffprobe():
    probe = shutil.which("ffprobe")
    if probe:
        return probe
    bundled = Path(__file__).resolve().parents[1] / "runtime/pi-1.6.12/vendor/bin/linux-x86_64/ffprobe"
    return str(bundled) if bundled.is_file() else None
ROUND = ("轮次","交付轮次","轮数")
DETAIL = [MODEL, ROUND, ("作答实例","实例编号","作答项编号","实例ID","题号"), ("来源判定","判定","实例判定"), ("来源得分","得分","分数"), ("证据评价","取证评价")]
SUMMARY = [MODEL, ROUND, ("正确项数","正确数","正确题数","已判正确","正确"), ("已评分项数","已评分题数","已评分实例","有数字得分","已有分值"), ("正确率","逐题正确率","已评中正确比例"), ("本轮是否全对","整轮全对","本轮全对")]
EVIDENCE = {"充分","部分支持","不支持","未提供"}


def label(s):
    return re.sub(r'\s+', ' ', re.sub(r'[<>:"/\\|?*\x00-\x1f]', ' ', s)).strip().rstrip('.')


def sheet_data(sheet, columns):
    rows=iter(sheet.values)
    for header in rows:
        positions=[next((header.index(s) for s in options if s in header),None) for options in columns]
        if positions[0] is not None and positions[1] is not None:
            break
    else:
        return {}, [options[0] for options in columns]
    missing=[options[0] for options,i in zip(columns,positions) if i is None]
    plan_col=next((header.index(k) for k in ("计划 ID","计划ID","plan_id") if k in header),None)
    data={}
    for row in rows:
        vals=[row[i] if i is not None and i<len(row) else None for i in positions]
        if not any(vals): continue
        if columns==SUMMARY and vals[0] not in MODELS and all(v is None for v in vals[1:]): continue
        m=re.fullmatch(r'(?:round-)?(\d+)',str(vals[1]))
        require(m and int(m[1])>0,"非法轮次："+str(vals[:2]))
        key=(vals[0],int(m[1]))
        if columns==DETAIL: key+= (vals[2],)
        require(key not in data,"重复评分键："+str(key))
        if columns==DETAIL: vals.append(row[plan_col] if plan_col is not None and plan_col<len(row) else None)
        data[key]=vals
    return data,missing


def difficulty(states):
    # Only consecutive confirmed failures within the first five rounds count.
    # Combining separate plans requires reconciliation outside this per-plan rule.
    if any(n>5 for n in states): return "待核对跨计划轮次"
    if any(states.get(n)=="未全对" and states.get(n+1)=="未全对" for n in range(1,5)): return "达标"
    success=sum(x=="全对" for x in states.values())
    if success>=4: return "未达标"
    if all(states.get(n) in {"全对","未全对"} for n in range(1,6)): return "达标" if success<=3 else "未达标"
    return "未能判定"


def answer_of(response):
    for candidate in response.get("candidates",[]):
        value="".join(p.get("text","") for p in candidate.get("content",{}).get("parts",[]) if not p.get("thought")).strip()
        try:
            obj=json.loads(re.sub(r'^' + chr(96)*3 + r'(?:json)?\s*|\s*' + chr(96)*3 + r'$', '', value))
            if isinstance(obj,dict) and isinstance(obj.get("answer_text"),str): return obj["answer_text"]
        except ValueError: pass
    if isinstance(response.get("content"), list):
        value="".join(b.get("text","") for b in response.get("content",[]) if isinstance(b,dict) and b.get("type")=="text").strip()
        if value:
            try:
                obj=json.loads(re.sub(r'^' + chr(96)*3 + r'(?:json)?\s*|\s*' + chr(96)*3 + r'$', '', value))
                if isinstance(obj,dict) and isinstance(obj.get("answer_text"),str): return obj["answer_text"]
            except ValueError: pass
    return None


def input_of(request):
    for c in request.get("contents",[]):
        for p in c.get("parts",[]):
            txt=p.get("text","")
            if "INPUT DATA:" in txt:
                try: return json.loads(txt.rsplit("INPUT DATA:",1)[1])
                except ValueError: pass
    for msg in request.get("messages",[]):
        content = msg.get("content")
        blocks = content if isinstance(content, list) else ([{"type": "text", "text": content}] if isinstance(content, str) else [])
        for b in blocks:
            if isinstance(b, dict) and b.get("type") in (None, "text"):
                txt = b.get("text", "")
                if "INPUT DATA:" in txt:
                    try: return json.loads(txt.rsplit("INPUT DATA:", 1)[1])
                    except ValueError: pass
    return None


def inspect_case(path,reports,filename=None,manual=None,required_models=None):
    req_models=None
    checks=[]
    def add(name,status,detail):
        checks.append(dict(item=name,status=status,detail=detail))
    def check(name,errors,ok):
        add(name,"整改" if errors else "通过",errors or ok)
    with ZipFile(path) as z:
        ns=[n for n in z.namelist() if not n.endswith("/")]
        require(len(ns)==len(set(ns)) and z.testzip() is None,"ZIP 重名或 CRC 异常")
        inners=[n for n in ns if '/' not in n and n.endswith('_VideoQA.zip')]
        require(len(inners)==1,'根目录需要唯一的 *_VideoQA.zip')
        inner=inners[0];prefix='rollout/'+inner[:-len('_VideoQA.zip')]+'/'
        with z.open(inner) as stream:
            h=file_digest(stream,"sha256").hexdigest()
            stream.seek(0)
            with ZipFile(stream) as iz:
                require(sorted(iz.namelist())==['questions.json','video.mp4'] and iz.testzip() is None,"内包布局或 CRC 错误")
                raw=iz.read('questions.json');doc=json.loads(raw);items=items_for(doc)
                probe=_resolve_ffprobe()
                if probe:
                    with TemporaryDirectory() as tmp:
                        media=Path(tmp)/"video.mp4"
                        with iz.open("video.mp4") as a,media.open("wb") as b:shutil.copyfileobj(a,b)
                        t=subprocess.run([probe,"-v","error","-select_streams","v:0","-show_entries","stream=width,height:format=duration","-of","json",str(media)],capture_output=True)
                        m=json.loads(t.stdout) if t.returncode==0 else {}
                        if m.get("streams") and m.get("format",{}).get("duration"):
                            v=m["streams"][0];seconds=float(m["format"]["duration"])
                            add("视频时长及短边","通过" if 300<=seconds<=900 and min(v["width"],v["height"])>=720 else "整改",[seconds,v["width"],v["height"]])
                        else:add("视频时长及短边","待确认","无法取得原片视频轨信息")
                else:add("视频时长及短边","待确认","环境缺 ffprobe")
        add("题库结构","通过",{"独立父题":len(doc["questions"]),"对话轮":sum(map(len,doc.get("dialogues",[]))),"实例":len(items),"多时点":[q["question_id"] for q in doc["questions"] if q.get("instances")],"对话依赖":{q["question_id"]:q.get("depends_on_question_ids",[]) for g in doc.get("dialogues",[]) for q in g}})
        check("内外题卡字节",[] if z.read(prefix+"questions.json")==raw else ["两处内容不同"],"一致")
        pi="待确认"
        try:
            report=platform_result(reports,{"result":"qc-result.json","report":"qc-report.md"},h,len(items))
            require(z.read("qc-report.md")==report,"包内 Markdown 与平台归档报告不同")
            pi="通过"
            result=json.loads((reports/"qc-result.json").read_bytes())
            add("pi 1.6.12 同版平台测试","通过",dict(questions=result.get("questionRecordCount"),instances=len(items),language=result.get("languageCheck")))
        except (ValueError,OSError,KeyError) as e:
            pi="待确认"
            try:
                terminal=json.loads((reports/"qc-result.json").read_bytes())
                if terminal.get("inputVersion")==h and (terminal.get("outcome"),terminal.get("autoQcResult"))==("not_passed","unproved"):
                    pi="退修"
            except (OSError,ValueError): pass
            add("pi 1.6.12 同版平台测试","整改" if pi=="退修" else "待确认",str(e))
        title=label(doc['video_title']);category=label(doc['video_category'])
        pattern=re.escape(category+'_'+title+'_')+r'(\d{4})\.zip'
        match=re.fullmatch(pattern,filename or path.name)
        try: valid=bool(match and datetime.strptime('2000'+match[1],'%Y%m%d'))
        except ValueError: valid=False
        check("外包命名",[] if valid else [f"应为 {category}_{title}_MMDD.zip"],filename or path.name)
        wb=load_workbook(BytesIO(z.read(prefix+'scores.xlsx')),read_only=True,data_only=True)
        try:
            details,missing_detail=sheet_data(wb['逐题结果'],DETAIL)
            totals,missing_summary=sheet_data(wb['汇总'],SUMMARY)
        finally:wb.close()
        check("明细必需列",missing_detail,"齐全")
        check("汇总必需列",missing_summary,"齐全")
        ev=[];scores=[];empty=0; statuses=Counter()
        for k,row in details.items():
            verdict,points,evidence=row[3:6]
            statuses[str(verdict)]+=1
            if evidence not in EVIDENCE:ev.append(k)
            if verdict in ('正确','错误'):
                if type(points) not in (int,float) or points!=int(verdict=='正确'):scores.append(k)
            elif points is None:empty+=1
            else:scores.append(k)
        check("证据评价",ev,"全部为规定枚举")
        check("判定与数值一致、待评留空",scores,{"留空":empty,"状态数":dict(statuses)})
        logs=defaultdict(dict);unknown=[]
        for n in set(ns)-{inner,"qc-report.md",prefix+"questions.json",prefix+"scores.xlsx"}:
            m=re.fullmatch(re.escape(prefix)+r'([^/]+)/round-(\d{2,})/([^/]+)\.(request|response)\.json',n)
            if not m:unknown.append(n);continue
            k=(m[1],int(m[2]),m[3]);logs[k][m[4]]=json.loads(z.read(n))
        check("目录及实例归属",unknown+[k for k in set(logs)|set(details) if k[2] not in items or k[0] not in MODELS],"结构正确")
        paired=set();log_errors=[];ctx_errors=[];metadata=[];unread=[];redeemed=[]; identities=Counter()
        for k,pair in sorted(logs.items()):
            model,rnd,i=k
            if set(pair)!={'request','response'}:log_errors.append(k);continue
            req,res=pair['request'],pair['response'];kind=log_kind(req,'request')
            if not kind or not log_kind(res,'response') or req.get('model')!=model:
                log_errors.append(k);continue
            paired.add(k);identities[kind]+=1
            if kind=='workbook_reconstruction':redeemed.append(k)
            is_gemini_meta = all(res.get(x) for x in ('modelVersion','responseId','usageMetadata'))
            is_anthropic_meta = all(res.get(x) for x in ('model','id','usage'))
            if not (is_gemini_meta or is_anthropic_meta):metadata.append(k)
            if i not in items:continue
            q,a=items[i];payload=input_of(req)
            if not isinstance(payload,dict):unread.append(k);continue
            if payload.get('question')!=q.get('question_text') or payload.get('cutoff_sec')!=a.get('query_time_sec'):ctx_errors.append([k,"题干或截止秒"])
            prior=payload.get('prior_generated_turns',[])
            if not isinstance(prior,list) or not all(isinstance(p,dict) for p in prior):
                ctx_errors.append([k,"前轮格式"]);continue
            ids=[p.get('question_id') for p in prior]
            if not set(q.get('depends_on_question_ids',[]))<=set(ids):ctx_errors.append([k,"缺依赖前轮"])
            allowed=[]
            for group in doc.get('dialogues',[]):
                order=[x['question_id'] for x in group]
                if q['question_id'] in order:allowed=order[:order.index(q['question_id'])];break
            if ids!=[x for x in allowed if x in ids]:ctx_errors.append([k,"前轮顺序或归属"])
            for prev in prior:
                anchor=prev.get('question_id')
                original=answer_of(logs.get((model,rnd,anchor),{}).get('response',{}))
                if not original:unread.append(k)
                elif prev.get('answer_text')!=original:ctx_errors.append([k,anchor,"前轮原答不同"])
        check("调用配对及请求模型",log_errors or ([] if paired else ["未找到调用对"]),{"已配对":len(paired),"来源":dict(identities)})
        check("返回元数据",metadata,"模型版本、响应标识与用量元数据齐全")
        if redeemed:add("历史请求来源","待确认",redeemed)
        add("题干、截止秒与前轮实答","整改" if ctx_errors else "待确认" if unread else "通过",{"错误":ctx_errors,"无法交叉核验":unread,"已检查配对":len(paired)})
        incomplete=[];summary_errors=[]; round_results={m:{} for m in MODELS};round_rows=[]
        keys={k[:2] for k in set(details)|set(logs)}|set(totals)
        req_models=resolve_required_models(required_models, observed_models={m for m, _ in keys})
        for model,rnd in sorted(keys):
            closed=[];ungraded=[];absent=[];pending=[]
            for ident in items:
                k=model,rnd,ident;row=details.get(k)
                if k not in paired:absent.append(ident)
                if not row or row[3] not in ('正确','错误') or type(row[4]) not in (float,int) or row[4]!=int(row[3]=='正确'):
                    ungraded.append(ident)
                    if row and row[3]=='待复核':pending.append(ident)
                else:closed.append(row[4])
            state="无效轮" if absent or ungraded else "全对" if all(closed) else "未全对"
            rr=dict(model=model,round=rnd,state=state,correct=int(sum(closed)),scored=len(closed),missing_pairs=absent,ungraded=ungraded,pending_review=pending)
            round_rows.append(rr);round_results.setdefault(model,{})[rnd]=state
            if state=="无效轮":incomplete.append([model,rnd])
            row=totals.get((model,rnd))
            if not row:summary_errors.append([model,rnd,"缺本轮汇总"]);continue
            if not missing_summary:
                _,_,c,n,rate,all_correct=row
                wanted=sum(closed)/len(closed) if closed else None
                if isinstance(rate,str) and rate.endswith('%'):
                    try:rate=float(rate[:-1])/100
                    except ValueError:pass
                if c!=sum(closed) or n!=len(closed) or (wanted is not None and (type(rate) not in (float,int) or abs(rate-wanted)>0.00051)) or (wanted is None and rate not in (None,'')):
                    summary_errors.append([model,rnd,"计数或已评分正确率不符"])
                allowed={'全对':('是',True,'全对'),'未全对':('否',False,'未全对'),'无效轮':('待评完','待确认','待复核','未完成','无效轮',None,'')}[state]
                if all_correct not in allowed:summary_errors.append([model,rnd,"本轮是否全对不符"])
        check("逐轮完整性",incomplete,"所有已列轮次完整")
        add("汇总值复算","整改" if summary_errors else "待确认" if missing_summary else "通过",summary_errors or ("字段缺失" if missing_summary else "与明细相符"))
        levels={}
        for model in MODELS:
            if round_results[model]:
                levels[model]=difficulty(round_results[model])
            elif model not in req_models:
                levels[model]="跳过（未要求）"
            else:
                levels[model]="未能判定"
            plans={row[6] for k,row in details.items() if k[0]==model and row[6]}
            if len(plans)>1: levels[model]="待按原实测计划分别核定"
        has_fail="未达标" in levels.values()
        has_plan_conflict=any(v in ("待核对跨计划轮次","待按原实测计划分别核定") for v in levels.values())
        req_passed=all(levels[m]=="达标" for m in req_models)
        diff_status="整改" if has_fail else "通过" if (req_passed and not has_plan_conflict) else "待确认"
        add("必需模型难度",diff_status,{"required_models":req_models,"levels":levels})
        manual_items=["画面水印、音轨语言与字幕、时长是否由静帧或循环凑成","题面、答案及文字证据的英文要求","评分裁定与来源可追溯"]
        if any(a.get('query_time_sec') is not None for _,a in items.values()):manual_items.append("限时实例实际输入媒体或项目认可的截断方式")
        members={}
        for n in sorted(ns):
            with z.open(n) as f: members[n]=file_digest(f,"sha256").hexdigest()
        binding=sha256(json.dumps(members,sort_keys=True,ensure_ascii=False).encode("utf-8")).hexdigest()
        signoff={}
        if manual:
            signoff=json.loads(Path(manual).read_bytes())
            require(signoff.get("members_sha256")==binding,"人工记录与当前 case 成员指纹不匹配")
        for name in manual_items:
            item=signoff.get("checks",{}).get(name,{})
            status=item.get("status","待确认")
            require(status in ("通过","整改","待确认") and (status=="待确认" or (isinstance(item.get("evidence"),str) and item["evidence"].strip())),"人工裁定需要证据定位")
            add(name,status,item.get("evidence","需要审片、源数据或项目方确认"))
    states={x['status'] for x in checks}
    return {"members_sha256":binding,"platform_test":pi,"required_models":req_models,"case_acceptance":"整改" if "整改" in states else "待确认" if "待确认" in states else "通过","checks":checks,"rounds":round_rows,"difficulty":levels}

