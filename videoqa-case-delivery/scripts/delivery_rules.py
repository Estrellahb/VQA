"""Project delivery conventions and version-bound pi terminal results."""
import json
import re
import unicodedata
from materials import component, require, source


def archive_key(doc, preferred=None):
    vid=component(doc["video_id"])
    if preferred:
        key=preferred
    elif re.fullmatch(r"[A-Za-z0-9_-]+",vid) and re.search("[a-zA-Z]",vid):
        key=vid
    else:
        title=unicodedata.normalize("NFKD",doc.get("video_title","")).encode("ascii","ignore").decode()
        slug=re.sub("[^a-z0-9]+","_",title.lower()).strip("_")
        require(slug,"请根据视频题名提供 archive_key 英文短名")
        key=slug+"_"+vid if vid.isascii() and vid.isdigit() else slug
    require(isinstance(key,str) and re.fullmatch(r"[A-Za-z0-9_-]+",key) and re.search("[A-Za-z]",key),"归档名须是含英文字母的 ASCII 标识")
    return component(key)


def log_kind(obj, side):
    if not isinstance(obj,dict) or not obj or str(obj.get("responseId","") or obj.get("id","")).upper().startswith("SIMULATED"):
        return None
    p=obj.get("_provenance")
    reconstructed=isinstance(p,dict) and (p.get("recordType")=="workbook_reconstruction" or p.get("originalApiLogAvailable") is False)
    if side=="request":
        if not obj.get("contents") and not obj.get("messages"):
            return None
        if reconstructed: return "workbook_reconstruction"
        raw = str(obj)
        if "[VIDEO_BASE64_OMITTED]" in raw: return "video_omitted"
        if "[IMAGE_BASE64_OMITTED]" in raw: return "image_omitted"
    elif reconstructed or not (obj.get("candidates") or obj.get("choices") or (obj.get("type")=="message" and obj.get("content"))):
        return None
    return "supplied"


def platform_result(base,m,input_hash,count):
    require(m.get("report") and m.get("result"),"请提供本轮 pi 1.6.12 的 qc-result.json 与 qc-report.md。只有 Markdown 时运行配套 pi 审核。")
    with source(base,m["result"]) as f: result=json.load(f)
    with source(base,m["report"]) as f: report=f.read()
    text=report.decode("utf-8-sig")
    require(result.get("inputVersion")==input_hash and re.search(
        r"输入版本："+re.escape(input_hash)+r"(?:。|\s|$)",text),"pi 报告与最终内包指纹不一致，请重新检测")
    coverage=result.get("coverage") or {}
    require(result.get("ruleVersion")=="videoqa-supplier-6.3-captions-silent-qa" and
            (result.get("outcome"),result.get("autoQcResult"))==("passed","aproved") and
            result.get("checkStatus")=="complete" and result.get("stage")=="content" and
            result.get("formatCheck")==result.get("languageCheck")=="passed" and
            result.get("contentCheck")=="complete" and coverage.get("all_verified_correct") is True and
            coverage.get("total")==count==result.get("answerableInstanceCount") and
            re.search(r"(?m)^\*\*本轮结论：通过\*\*\s*$",text),
            "pi 未对该版内包给出全部通过的终态，请查看原报告")
    return report
