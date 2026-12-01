#!/usr/bin/env python3
"""Inspection, human-in-the-loop Excel review, trajectory viewer, and gated Google Drive upload
for pi-packaged VQA delivery ZIPs in <VQA_ROOT>/deliveries/.
"""
from __future__ import annotations

from collections import OrderedDict
from datetime import datetime
import hashlib
import io
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import threading
import time
from typing import Any
import xml.etree.ElementTree as ET
import zipfile

import openpyxl

try:
    from dashboard.remote_api import ApiError, atomic_write_json, read_json_safe
except ImportError:
    from remote_api import ApiError, atomic_write_json, read_json_safe  # type: ignore[no-redef]


FORBIDDEN_PENDING_TERMS = (
    "待审核",
    "待复核",
    "待评分",
    "待评完",
    "待确认",
    "待评价",
    "人工复核",
    "未完成",
)

VALID_VERDICTS = ("正确", "错误")
EVIDENCE_OPTIONS = ("充分", "部分支持", "不支持", "未提供")
REQUIRED_OPUS_MODEL = "claude-opus-5-5"
REQUIRED_GEMINI_MODELS = ("gemini-4-neon", "gemini-4-argon")

_OOXML_MAIN_NS = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
_OOXML_REL_NS = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
ET.register_namespace("", _OOXML_MAIN_NS)

_MODEL_HEADER_ALIASES = ("模型", "请求模型", "模型名称")
_ROUND_HEADER_ALIASES = ("轮次", "交付轮次", "轮数")
_SUM_EXPECTED_ALIASES = ("应评作答项", "应评项数", "应评题数")
_SUM_CORRECT_ALIASES = ("正确项数", "正确数", "正确题数", "已判正确", "正确")
_SUM_SCORED_ALIASES = ("已评分项数", "已评分题数", "已评分实例", "有数字得分", "已有分值")
_SUM_ACC_ALIASES = ("逐题正确率", "正确率", "已评中正确比例")
_SUM_ALL_ALIASES = ("整轮全对", "本轮是否全对", "本轮全对")
_SUM_NEXT_ALIASES = ("下一步",)

_SUMMARY_CACHE_LOCK = threading.Lock()
_SUMMARY_CACHE: dict[tuple[str, float, int], dict[str, Any]] = {}
_ZIP_WRITE_LOCK = threading.Lock()


def _fmt_mtime(ts: float | None) -> str:
    if not ts:
        return ""
    return datetime.fromtimestamp(ts).strftime("%Y-%m-%d %H:%M:%S")


def _contains_forbidden_term(text: Any) -> str | None:
    if text is None:
        return None
    s = str(text)
    for kw in FORBIDDEN_PENDING_TERMS:
        if kw in s:
            return kw
    return None


def _normalize_round(raw: Any) -> str:
    s = str(raw or "").strip()
    m = re.fullmatch(r"(?:round[-_\s]?|r)(\d+)", s, re.I)
    if m:
        return f"round-{int(m.group(1)):02d}"
    if s.isdigit():
        return f"round-{int(s):02d}"
    return s


def _parse_detail_headers(ws: Any) -> tuple[int, dict[str, int]]:
    """Locate header row (usually row 6) and map semantic column names to 1-based col indices."""
    header_row = 6
    for r in range(1, min(ws.max_row + 1, 15)):
        vals = [str(ws.cell(r, c).value or "").strip() for c in range(1, ws.max_column + 1)]
        if "模型" in vals and ("判定" in vals or "来源判定" in vals):
            header_row = r
            break

    col_map: dict[str, int] = {}
    for c in range(1, ws.max_column + 1):
        h = str(ws.cell(header_row, c).value or "").strip()
        if h in ("模型", "请求模型"):
            col_map["model"] = c
        elif h == "轮次":
            col_map["round"] = c
        elif h in ("题号", "作答实例"):
            col_map.setdefault("question_id", c)
        elif h in ("判定", "来源判定"):
            col_map["verdict"] = c
        elif h in ("得分", "来源得分"):
            col_map["score"] = c
        elif h == "证据评价":
            col_map["evidence"] = c
        elif h in ("判分理由", "来源判分理由"):
            col_map["reason"] = c
        elif h == "模型原回答":
            col_map["model_answer"] = c

    # Fallbacks matching standard 7-col layout
    col_map.setdefault("model", 1)
    col_map.setdefault("round", 2)
    col_map.setdefault("question_id", 3)
    col_map.setdefault("verdict", 4)
    col_map.setdefault("score", 5)
    col_map.setdefault("evidence", 6)
    col_map.setdefault("reason", 7)
    return header_row, col_map


def _find_xlsx_member(zf: zipfile.ZipFile) -> str | None:
    cands = [n for n in zf.namelist() if n.endswith("scores.xlsx") and not Path(n).name.startswith(".")]
    if cands:
        return sorted(cands, key=len)[0]
    other = [n for n in zf.namelist() if n.endswith(".xlsx") and not Path(n).name.startswith(".")]
    return sorted(other, key=len)[0] if other else None


def _find_questions_member(zf: zipfile.ZipFile) -> str | None:
    cands = [n for n in zf.namelist() if n.endswith("/questions.json") or n == "questions.json"]
    return sorted(cands, key=len)[0] if cands else None


def _find_archive_key(zf: zipfile.ZipFile, xlsx_member: str | None) -> str:
    if xlsx_member:
        parts = Path(xlsx_member).parts
        if len(parts) >= 3 and parts[0] == "rollout":
            return parts[1]
    for n in zf.namelist():
        parts = Path(n).parts
        if len(parts) >= 2 and parts[0] == "rollout":
            return parts[1]
    return ""


def _parse_trajectory_members(zf: zipfile.ZipFile) -> dict[tuple[str, str, str], dict[str, str]]:
    """Map (model, round_name, qid) -> {request_member, response_member}."""
    idx: dict[tuple[str, str, str], dict[str, str]] = {}
    pat = re.compile(r"^rollout/[^/]+/([^/]+)/([^/]+)/([^/]+)\.(request|response)\.json$")
    for name in zf.namelist():
        m = pat.match(name)
        if not m:
            continue
        model, rnd, qid, side = m.groups()
        key = (model, _normalize_round(rnd), qid)
        entry = idx.setdefault(key, {"model": model, "round": _normalize_round(rnd), "raw_round": rnd, "question_id": qid})
        entry[f"{side}_member"] = name
    return idx


def _build_question_lookup(qdoc: dict[str, Any] | None) -> dict[str, dict[str, Any]]:
    """Build lookup from Q01 / Q05_I01 -> {question_text, answer_text, query_time_sec, subcategory, evidence}."""
    out: dict[str, dict[str, Any]] = {}
    if not isinstance(qdoc, dict):
        return out

    def _register(qid: str, q_obj: dict[str, Any], inst: dict[str, Any] | None = None) -> None:
        src = inst or q_obj
        out[qid] = {
            "question_id": qid,
            "parent_id": str(q_obj.get("question_id") or qid),
            "question_text": str(src.get("question_text") or q_obj.get("question_text") or ""),
            "question_text_zh": str(src.get("question_text_zh") or q_obj.get("question_text_zh") or ""),
            "answer_text": str(src.get("answer_text") or q_obj.get("answer_text") or ""),
            "answer_text_zh": str(src.get("answer_text_zh") or q_obj.get("answer_text_zh") or ""),
            "query_time_sec": src.get("query_time_sec", q_obj.get("query_time_sec")),
            "subcategory": str(q_obj.get("question_subcategory") or ""),
            "evidence": src.get("evidence") or q_obj.get("evidence") or [],
        }

    for q in qdoc.get("questions") or []:
        if not isinstance(q, dict):
            continue
        qid = str(q.get("question_id") or "")
        if qid:
            _register(qid, q)
        for idx, inst in enumerate(q.get("instances") or q.get("time_points") or [], 1):
            if not isinstance(inst, dict):
                continue
            pos_id = f"{qid}_I{idx:02d}"
            iid = str(inst.get("instance_id") or pos_id)
            _register(iid, q, inst)
            if pos_id != iid:
                _register(pos_id, q, inst)

    for dlg in qdoc.get("dialogues") or []:
        turns = dlg if isinstance(dlg, list) else (dlg.get("turns") if isinstance(dlg, dict) else None)
        for turn in turns or []:
            if not isinstance(turn, dict):
                continue
            tid = str(turn.get("question_id") or turn.get("turn_id") or "")
            if tid:
                _register(tid, turn)
    return out


def _evaluate_detail_row(
    row_index: int,
    model: str,
    rnd: str,
    qid: str,
    verdict: str,
    score_raw: Any,
    evidence: str,
    reason: str,
) -> tuple[bool, list[dict[str, Any]], int | None]:
    """Validate one Excel detail row; returns (is_pending_or_noncompliant, issues, normalized_score)."""
    issues: list[dict[str, Any]] = []
    score: int | None = None
    if score_raw is not None and str(score_raw).strip() != "":
        try:
            fval = float(score_raw)
            if fval in (0.0, 1.0):
                score = int(fval)
        except (TypeError, ValueError):
            pass

    if verdict not in VALID_VERDICTS:
        issues.append({
            "row_index": row_index,
            "model": model,
            "round": rnd,
            "question_id": qid,
            "field": "判定",
            "reason": f"判定值不合规：{verdict or '(空)'}（必须为「正确」或「错误」）",
        })
    if score not in (0, 1):
        issues.append({
            "row_index": row_index,
            "model": model,
            "round": rnd,
            "question_id": qid,
            "field": "得分",
            "reason": f"得分缺失或无效：{score_raw!r}（必须为 1 或 0）",
        })
    elif verdict == "正确" and score != 1:
        issues.append({
            "row_index": row_index,
            "model": model,
            "round": rnd,
            "question_id": qid,
            "field": "得分",
            "reason": "判定为「正确」但得分不是 1",
        })
    elif verdict == "错误" and score != 0:
        issues.append({
            "row_index": row_index,
            "model": model,
            "round": rnd,
            "question_id": qid,
            "field": "得分",
            "reason": "判定为「错误」但得分不是 0",
        })

    evidence_has_forbidden = False
    for fname, fval in (("判定", verdict), ("证据评价", evidence), ("判分理由", reason)):
        hit = _contains_forbidden_term(fval)
        if hit:
            if fname == "证据评价":
                evidence_has_forbidden = True
            issues.append({
                "row_index": row_index,
                "model": model,
                "round": rnd,
                "question_id": qid,
                "field": fname,
                "reason": f"{fname}包含不合规待审字眼「{hit}」",
            })

    if not evidence_has_forbidden and evidence not in EVIDENCE_OPTIONS:
        issues.append({
            "row_index": row_index,
            "model": model,
            "round": rnd,
            "question_id": qid,
            "field": "证据评价",
            "reason": f"证据评价不在规定枚举内：{evidence or '(空)'}（必须为 充分 / 部分支持 / 不支持 / 未提供）",
        })

    return bool(issues), issues, score


def _sop_label(text: str) -> str:
    """Match sop_audit.label() sanitization for standard group delivery filenames."""
    return re.sub(r"\s+", " ", re.sub(r'[<>:"/\\|?*\x00-\x1f]', " ", str(text or ""))).strip().rstrip(".")


def compute_standard_delivery_filename(
    qdoc: dict[str, Any] | None,
    *,
    current_name: str = "",
    date_mmdd: str | None = None,
) -> tuple[str | None, bool]:
    """Compute SOP group delivery filename: {category}_{title}_{MMDD}.zip.

    Returns (recommended_name, already_matches_standard_rule).
    If current_name already matches {category}_{title}_{MMDD}.zip with a valid date,
    keeps current_name and returns already_matches_standard_rule=True.
    """
    if not isinstance(qdoc, dict):
        return None, False
    category = _sop_label(str(qdoc.get("video_category") or ""))
    title = _sop_label(str(qdoc.get("video_title") or ""))
    if not category or not title:
        return None, False
    prefix = f"{category}_{title}_"
    if current_name:
        m = re.fullmatch(re.escape(prefix) + r"(\d{4})\.zip", current_name)
        if m:
            try:
                datetime.strptime("2000" + m.group(1), "%Y%m%d")
                return current_name, True
            except ValueError:
                pass
    mmdd = date_mmdd or datetime.now().strftime("%m%d")
    return f"{prefix}{mmdd}.zip", False


def _find_sheet_xml_path(zf: zipfile.ZipFile, sheet_name: str) -> str:
    wb_root = ET.fromstring(zf.read("xl/workbook.xml"))
    rels_root = ET.fromstring(zf.read("xl/_rels/workbook.xml.rels"))
    rel_map = {el.attrib["Id"]: el.attrib["Target"] for el in rels_root if "Id" in el.attrib and "Target" in el.attrib}
    for sh in wb_root.findall(f".//{{{_OOXML_MAIN_NS}}}sheet"):
        if sh.attrib.get("name") == sheet_name:
            rid = sh.attrib.get(f"{{{_OOXML_REL_NS}}}id")
            if rid and rid in rel_map:
                target = rel_map[rid].lstrip("/")
                return target if target.startswith("xl/") else f"xl/{target}"
    raise KeyError(f"Worksheet not found in workbook: {sheet_name}")


def _find_summary_header_and_cols(ws_sum: Any) -> tuple[int | None, dict[str, int]]:
    """Locate 汇总 header row and map SOP summary column aliases to 1-based column indices."""
    hdr_row: int | None = None
    headers: list[str] = []
    for r in range(1, min(ws_sum.max_row + 1, 16)):
        vals = [str(ws_sum.cell(r, c).value or "").strip() for c in range(1, ws_sum.max_column + 1)]
        if any(a in vals for a in _MODEL_HEADER_ALIASES) and any(a in vals for a in _ROUND_HEADER_ALIASES):
            hdr_row = r
            headers = vals
            break
    if hdr_row is None:
        return None, {}

    def _col(aliases: tuple[str, ...]) -> int | None:
        for name in aliases:
            if name in headers:
                return headers.index(name) + 1
        return None

    col_map: dict[str, int] = {}
    for key, aliases in (
        ("model", _MODEL_HEADER_ALIASES),
        ("round", _ROUND_HEADER_ALIASES),
        ("expected", _SUM_EXPECTED_ALIASES),
        ("correct", _SUM_CORRECT_ALIASES),
        ("scored", _SUM_SCORED_ALIASES),
        ("accuracy", _SUM_ACC_ALIASES),
        ("all_correct", _SUM_ALL_ALIASES),
        ("next_step", _SUM_NEXT_ALIASES),
    ):
        idx = _col(aliases)
        if idx is not None:
            col_map[key] = idx
    return hdr_row, col_map


def _inject_summary_formulas_and_cache_bytes(
    xlsx_bytes: bytes,
    *,
    summary_sheet: str = "汇总",
    detail_sheet: str | None = None,
) -> bytes:
    """Rewrite 汇总 live COUNTIFS/IF formulas and inject exact OOXML <v> cached values.

    Guarantees both Excel (live formulas) and openpyxl(..., data_only=True) (used by
    sop_audit.py / deliver.py audit) read identical numbers and properly typed strings
    (with t="str" on string formula results so openpyxl never fails with ValueError).
    """
    wb = openpyxl.load_workbook(io.BytesIO(xlsx_bytes), data_only=False)
    det_name = detail_sheet if (detail_sheet and detail_sheet in wb.sheetnames) else (
        "逐题结果" if "逐题结果" in wb.sheetnames else wb.sheetnames[-1]
    )
    ws_det = wb[det_name]
    det_hdr_row, det_cols = _parse_detail_headers(ws_det)
    det_start = det_hdr_row + 1
    det_end = det_start - 1

    stats: dict[tuple[str, str], dict[str, int]] = {}
    for r in range(det_start, ws_det.max_row + 1):
        m = str(ws_det.cell(r, det_cols["model"]).value or "").strip()
        rnd_raw = str(ws_det.cell(r, det_cols["round"]).value or "").strip()
        if not m or not rnd_raw:
            continue
        det_end = r
        key = (m, _normalize_round(rnd_raw))
        st = stats.setdefault(key, {"total": 0, "scored": 0, "correct": 0})
        st["total"] += 1
        sc = ws_det.cell(r, det_cols["score"]).value
        if sc in (0, 1, 0.0, 1.0, "0", "1"):
            st["scored"] += 1
            if int(float(sc)) == 1:
                st["correct"] += 1

    cache_values: dict[str, tuple[str, str]] = {}
    if summary_sheet in wb.sheetnames and det_end >= det_start:
        ws_sum = wb[summary_sheet]
        sum_hdr_row, sum_cols = _find_summary_header_and_cols(ws_sum)
        if sum_hdr_row is not None and "model" in sum_cols and "round" in sum_cols:
            col_m_let = openpyxl.utils.get_column_letter(det_cols["model"])
            col_r_let = openpyxl.utils.get_column_letter(det_cols["round"])
            col_s_let = openpyxl.utils.get_column_letter(det_cols["score"])
            c_mod = sum_cols["model"]
            c_rnd = sum_cols["round"]
            c_exp = sum_cols.get("expected")
            c_cor = sum_cols.get("correct")
            c_sco = sum_cols.get("scored")
            c_acc = sum_cols.get("accuracy")
            c_all = sum_cols.get("all_correct")
            c_nxt = sum_cols.get("next_step")

            by_model: dict[str, list[tuple[str, dict[str, int]]]] = {}
            for r in range(sum_hdr_row + 1, ws_sum.max_row + 1):
                m = str(ws_sum.cell(r, c_mod).value or "").strip()
                rnd_raw = str(ws_sum.cell(r, c_rnd).value or "").strip()
                norm_rnd = _normalize_round(rnd_raw)
                if m and norm_rnd and (m, norm_rnd) in stats:
                    by_model.setdefault(m, []).append((norm_rnd, stats[(m, norm_rnd)]))

            for r in range(sum_hdr_row + 1, ws_sum.max_row + 1):
                m = str(ws_sum.cell(r, c_mod).value or "").strip()
                rnd_raw = str(ws_sum.cell(r, c_rnd).value or "").strip()
                norm_rnd = _normalize_round(rnd_raw)
                if not m or not norm_rnd or (m, norm_rnd) not in stats:
                    continue
                st = stats[(m, norm_rnd)]
                total, scored, correct = st["total"], st["scored"], st["correct"]
                all_pass = "待评完" if scored != total else ("是" if correct == total else "否")

                a_ref = f"{openpyxl.utils.get_column_letter(c_mod)}{r}"
                b_ref = f"{openpyxl.utils.get_column_letter(c_rnd)}{r}"
                c_ref = f"{openpyxl.utils.get_column_letter(c_exp)}{r}" if c_exp else ""
                d_ref = f"{openpyxl.utils.get_column_letter(c_cor)}{r}" if c_cor else ""
                e_ref = f"{openpyxl.utils.get_column_letter(c_sco)}{r}" if c_sco else ""

                if c_exp:
                    ws_sum.cell(r, c_exp).value = total
                if c_cor:
                    ws_sum.cell(r, c_cor).value = (
                        f"=COUNTIFS('{det_name}'!${col_m_let}${det_start}:${col_m_let}${det_end},{a_ref},"
                        f"'{det_name}'!${col_r_let}${det_start}:${col_r_let}${det_end},{b_ref},"
                        f"'{det_name}'!${col_s_let}${det_start}:${col_s_let}${det_end},1)"
                    )
                    cache_values[d_ref] = ("n", str(correct))
                if c_sco:
                    ws_sum.cell(r, c_sco).value = (
                        f"=COUNTIFS('{det_name}'!${col_m_let}${det_start}:${col_m_let}${det_end},{a_ref},"
                        f"'{det_name}'!${col_r_let}${det_start}:${col_r_let}${det_end},{b_ref},"
                        f"'{det_name}'!${col_s_let}${det_start}:${col_s_let}${det_end},\"<>\")"
                    )
                    cache_values[e_ref] = ("n", str(scored))
                if c_acc and d_ref and e_ref:
                    acc_ref = f"{openpyxl.utils.get_column_letter(c_acc)}{r}"
                    ws_sum.cell(r, c_acc).value = f'=IF({e_ref}=0,"",{d_ref}/{e_ref})'
                    if scored == 0:
                        cache_values[acc_ref] = ("str", "")
                    else:
                        cache_values[acc_ref] = ("n", repr(correct / scored))
                if c_all and c_ref and d_ref and e_ref:
                    all_ref = f"{openpyxl.utils.get_column_letter(c_all)}{r}"
                    ws_sum.cell(r, c_all).value = f'=IF({e_ref}<>{c_ref},"待评完",IF({d_ref}={c_ref},"是","否"))'
                    cache_values[all_ref] = ("str", all_pass)
                if c_nxt:
                    cur_next = ws_sum.cell(r, c_nxt).value
                    if not (isinstance(cur_next, str) and cur_next.startswith("=")):
                        m_rounds = by_model.get(m, [])
                        r_names = [x[0] for x in m_rounds]
                        idx = r_names.index(norm_rnd) if norm_rnd in r_names else -1
                        if scored != total:
                            nxt_label = "补齐评分/复核"
                        elif correct == total:
                            nxt_label = "未达难度要求（全对）"
                        elif idx >= 1 and m_rounds[idx - 1][1]["correct"] < m_rounds[idx - 1][1]["total"] and correct < total:
                            nxt_label = "可提前停止"
                        else:
                            nxt_label = "继续下一轮"
                        ws_sum.cell(r, c_nxt).value = nxt_label

    saved_buf = io.BytesIO()
    wb.save(saved_buf)
    saved_bytes = saved_buf.getvalue()
    if not cache_values:
        return saved_bytes

    out_buf = io.BytesIO()
    with zipfile.ZipFile(io.BytesIO(saved_bytes), "r") as zin:
        target_xml = _find_sheet_xml_path(zin, summary_sheet)
        root = ET.fromstring(zin.read(target_xml))
        for cell in root.findall(f".//{{{_OOXML_MAIN_NS}}}c"):
            coord = cell.attrib.get("r")
            if coord in cache_values:
                ctype, val = cache_values[coord]
                if ctype == "str":
                    cell.attrib["t"] = "str"
                else:
                    cell.attrib.pop("t", None)
                existing_v = cell.find(f"{{{_OOXML_MAIN_NS}}}v")
                if existing_v is not None:
                    cell.remove(existing_v)
                v_el = ET.SubElement(cell, f"{{{_OOXML_MAIN_NS}}}v")
                v_el.text = val
        patched_xml = ET.tostring(root, encoding="utf-8", xml_declaration=True)
        with zipfile.ZipFile(out_buf, "w", compression=zipfile.ZIP_DEFLATED) as zout:
            for item in zin.infolist():
                if item.filename == target_xml:
                    zout.writestr(item, patched_xml)
                else:
                    zout.writestr(item, zin.read(item.filename))
    return out_buf.getvalue()


def _check_scores_cache_ok(
    xlsx_bytes: bytes,
    summary_rows: list[dict[str, Any]],
) -> tuple[bool, str]:
    """Verify openpyxl(data_only=True) reads scores.xlsx cleanly and 汇总 cache matches details."""
    try:
        wb_val = openpyxl.load_workbook(io.BytesIO(xlsx_bytes), read_only=True, data_only=True)
    except Exception as exc:
        return False, f"公式缓存损坏（{type(exc).__name__}: {exc}）"

    try:
        if "汇总" not in wb_val.sheetnames:
            return True, "无汇总表"
        ws_sum = wb_val["汇总"]
        rows_iter = list(ws_sum.iter_rows(values_only=True))
    except Exception as exc:
        return False, f"读取汇总缓存失败（{type(exc).__name__}: {exc}）"
    finally:
        wb_val.close()

    hdr_idx: int | None = None
    headers: list[str] = []
    for idx, row in enumerate(rows_iter[:15]):
        vals = [str(v or "").strip() for v in row]
        if any(a in vals for a in _MODEL_HEADER_ALIASES) and any(a in vals for a in _ROUND_HEADER_ALIASES):
            hdr_idx = idx
            headers = vals
            break
    if hdr_idx is None:
        return True, "无标准汇总表头"

    def _c(aliases: tuple[str, ...]) -> int | None:
        for name in aliases:
            if name in headers:
                return headers.index(name)
        return None

    ci_mod = _c(_MODEL_HEADER_ALIASES)
    ci_rnd = _c(_ROUND_HEADER_ALIASES)
    ci_cor = _c(_SUM_CORRECT_ALIASES)
    ci_sco = _c(_SUM_SCORED_ALIASES)
    ci_acc = _c(_SUM_ACC_ALIASES)
    ci_all = _c(_SUM_ALL_ALIASES)
    if ci_mod is None or ci_rnd is None:
        return True, "无模型/轮次汇总列"

    expected_map = {(s["model"], s["round"]): s for s in summary_rows}
    seen = 0
    for row in rows_iter[hdr_idx + 1:]:
        m = str(row[ci_mod] if ci_mod < len(row) and row[ci_mod] is not None else "").strip()
        rnd_raw = str(row[ci_rnd] if ci_rnd < len(row) and row[ci_rnd] is not None else "").strip()
        key = (m, _normalize_round(rnd_raw))
        exp = expected_map.get(key)
        if not exp:
            continue
        seen += 1
        cor_v = row[ci_cor] if (ci_cor is not None and ci_cor < len(row)) else None
        sco_v = row[ci_sco] if (ci_sco is not None and ci_sco < len(row)) else None
        acc_v = row[ci_acc] if (ci_acc is not None and ci_acc < len(row)) else None
        all_v = row[ci_all] if (ci_all is not None and ci_all < len(row)) else None

        if ci_cor is not None and (not isinstance(cor_v, (int, float)) or int(cor_v) != exp["correct"]):
            return False, f"{m} {key[1]} 正确项数缓存缺失或不符（{cor_v!r} vs {exp['correct']}）"
        if ci_sco is not None and (not isinstance(sco_v, (int, float)) or int(sco_v) != exp["scored"]):
            return False, f"{m} {key[1]} 已评分项数缓存缺失或不符（{sco_v!r} vs {exp['scored']}）"
        if ci_acc is not None:
            if exp["scored"] == 0:
                if acc_v not in (None, ""):
                    return False, f"{m} {key[1]} 正确率缓存应为空"
            else:
                want = exp["correct"] / exp["scored"]
                if isinstance(acc_v, str) and acc_v.endswith("%"):
                    try:
                        acc_v = float(acc_v[:-1]) / 100.0
                    except ValueError:
                        acc_v = None
                if not isinstance(acc_v, (int, float)) or abs(float(acc_v) - want) > 0.00051:
                    return False, f"{m} {key[1]} 正确率缓存缺失或不符（{acc_v!r}）"
        if ci_all is not None:
            want_all = "待评完" if exp["scored"] != exp["expected"] else ("是" if exp["correct"] == exp["expected"] else "否")
            if str(all_v or "").strip() != want_all:
                return False, f"{m} {key[1]} 整轮全对缓存缺失或不符（{all_v!r} vs {want_all!r}）"

    if expected_map and seen == 0:
        return False, "汇总表缺少对应轮次行"
    return True, "汇总公式与 OOXML 缓存一致（可直接过 deliver.py audit）"


def _find_non_sop_members(zf: zipfile.ZipFile) -> list[str]:
    """Return members outside the SOP delivery ZIP layout allowed by sop_audit.py."""
    ns = [n for n in zf.namelist() if not n.endswith("/")]
    inners = [n for n in ns if "/" not in n and n.endswith("_VideoQA.zip")]
    if len(inners) != 1:
        return []
    inner = inners[0]
    prefix = f"rollout/{inner[:-len('_VideoQA.zip')]}/"
    allowed_exact = {inner, "qc-report.md", prefix + "questions.json", prefix + "scores.xlsx"}
    traj_pat = re.compile(re.escape(prefix) + r"([^/]+)/round-(\d{2,})/([^/]+)\.(request|response)\.json$")
    extra = [n for n in ns if n not in allowed_exact and not traj_pat.fullmatch(n)]
    return sorted(extra)


def _compute_model_coverage(
    detail_rows: list[dict[str, Any]],
    traj_map: dict[tuple[str, str, str], dict[str, str]],
) -> dict[str, Any]:
    """Audit multi-model 2-round trajectory coverage (Opus 5.5 + at least one of Neon/Argon).

    Backwards-compatible: reported as advisory metadata in `compliance.model_coverage` so
    historical single/dual-model packages remain valid without forced backfill.
    """
    rounds_by_model: dict[str, set[str]] = {}
    for r in detail_rows:
        m = str(r.get("model") or "").strip()
        rnd = str(r.get("round") or "").strip()
        if m and rnd:
            rounds_by_model.setdefault(m, set()).add(rnd)

    traj_rounds_by_model: dict[str, set[str]] = {}
    for (m, rnd, _qid), info in traj_map.items():
        if info.get("request_member") and info.get("response_member"):
            traj_rounds_by_model.setdefault(m, set()).add(rnd)

    def _has_two_rounds(rset: set[str]) -> bool:
        return "round-01" in rset and "round-02" in rset

    models_with_two_rounds = [m for m, rset in rounds_by_model.items() if _has_two_rounds(rset)]
    traj_models_with_two_rounds = [m for m, rset in traj_rounds_by_model.items() if _has_two_rounds(rset)]

    has_opus_two_rounds = REQUIRED_OPUS_MODEL in models_with_two_rounds
    gemini_two_round_models = [m for m in REQUIRED_GEMINI_MODELS if m in models_with_two_rounds]
    has_gemini_two_rounds = bool(gemini_two_round_models)
    meets_rule = has_opus_two_rounds and has_gemini_two_rounds

    missing: list[str] = []
    if not has_opus_two_rounds:
        missing.append(f"缺少 {REQUIRED_OPUS_MODEL} 完整 2 轮")
    if not has_gemini_two_rounds:
        missing.append("缺少 gemini-4-neon 或 gemini-4-argon（至少其一）完整 2 轮")

    return {
        "rule": "claude-opus-5-5 (2 rounds) + gemini-4-neon or gemini-4-argon (2 rounds)",
        "rounds_by_model": {m: sorted(rset) for m, rset in rounds_by_model.items()},
        "models_with_two_rounds": models_with_two_rounds,
        "trajectory_models_with_two_rounds": traj_models_with_two_rounds,
        "has_opus_two_rounds": has_opus_two_rounds,
        "has_gemini_two_rounds": has_gemini_two_rounds,
        "gemini_models_with_two_rounds": gemini_two_round_models,
        "meets_new_multi_model_rule": meets_rule,
        "missing_requirements": missing,
    }


def _compute_summary_rows(detail_rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    groups: OrderedDict[tuple[str, str], list[dict[str, Any]]] = OrderedDict()
    for r in detail_rows:
        groups.setdefault((r["model"], r["round"]), []).append(r)

    summary_rows: list[dict[str, Any]] = []
    # Track round index per model to determine next_step
    by_model_rounds: dict[str, list[str]] = {}
    for model, rnd in groups:
        by_model_rounds.setdefault(model, []).append(rnd)

    for (model, rnd), items in groups.items():
        expected = len(items)
        scored = sum(1 for x in items if x["verdict"] in VALID_VERDICTS and x["score"] in (0, 1))
        correct = sum(1 for x in items if x["verdict"] == "正确" and x["score"] == 1)
        pending = sum(1 for x in items if x["is_pending"])
        acc = round(correct / scored * 100.0, 1) if scored > 0 else None
        if pending > 0 or scored != expected:
            all_correct = "待评完"
            next_step = "补齐审核"
        elif correct == expected:
            all_correct = "是"
            next_step = "未达难度要求（全对）"
        else:
            all_correct = "否"
            rounds_for_m = by_model_rounds.get(model, [])
            is_last = bool(rounds_for_m and rnd == rounds_for_m[-1])
            next_step = "可提前停止" if (is_last and len(rounds_for_m) >= 2) else "继续下一轮"
        summary_rows.append({
            "model": model,
            "round": rnd,
            "expected": expected,
            "correct": correct,
            "scored": scored,
            "pending": pending,
            "accuracy_pct": acc,
            "all_correct": all_correct,
            "next_step": next_step,
        })
    return summary_rows


def _unwrap_answer_text(raw_text: str) -> str:
    s = (raw_text or "").strip()
    if not s:
        return ""
    cleaned = s
    if cleaned.startswith("```"):
        cleaned = re.sub(r"^```(?:json)?\s*", "", cleaned, flags=re.I)
        cleaned = re.sub(r"\s*```$", "", cleaned)
    try:
        obj = json.loads(cleaned)
        if isinstance(obj, dict) and isinstance(obj.get("answer_text"), str):
            return obj["answer_text"].strip()
    except Exception:
        pass
    return s


def _extract_request_view(req_obj: Any) -> dict[str, Any]:
    if not isinstance(req_obj, dict):
        return {"model": "", "prompt_text": "", "media_summary": [], "raw": req_obj}

    model = str(req_obj.get("model") or "")
    prompts: list[str] = []
    media: list[str] = []

    # 1) Gemini format: contents[].parts[]
    if isinstance(req_obj.get("contents"), list):
        for turn in req_obj["contents"]:
            if not isinstance(turn, dict):
                continue
            role = str(turn.get("role") or "user")
            for part in turn.get("parts") or []:
                if not isinstance(part, dict):
                    continue
                if "text" in part and part["text"]:
                    prompts.append(f"[{role}] {part['text']}" if role != "user" else str(part["text"]))
                elif "inlineData" in part or "inline_data" in part:
                    idata = part.get("inlineData") or part.get("inline_data") or {}
                    mime = idata.get("mimeType") or idata.get("mime_type") or "binary"
                    vmeta = part.get("videoMetadata") or part.get("video_metadata") or {}
                    fps = f", fps={vmeta['fps']}" if "fps" in vmeta else ""
                    media.append(f"inlineData ({mime}{fps})")
                elif "fileData" in part or "file_data" in part:
                    fdata = part.get("fileData") or part.get("file_data") or {}
                    media.append(f"fileData ({fdata.get('mimeType') or fdata.get('fileUri') or 'file'})")

    # 2) Anthropic Messages / OpenAI Chat format: messages[]
    if isinstance(req_obj.get("messages"), list):
        if req_obj.get("system"):
            prompts.append(f"[system] {req_obj['system']}")
        img_count = 0
        for msg in req_obj["messages"]:
            if not isinstance(msg, dict):
                continue
            role = str(msg.get("role") or "user")
            content = msg.get("content")
            if isinstance(content, str):
                prompts.append(f"[{role}] {content}" if role != "user" else content)
            elif isinstance(content, list):
                for blk in content:
                    if not isinstance(blk, dict):
                        continue
                    btype = blk.get("type")
                    if btype == "text" and blk.get("text"):
                        prompts.append(f"[{role}] {blk['text']}" if role != "user" else str(blk["text"]))
                    elif btype in ("image", "image_url"):
                        img_count += 1
        if img_count:
            media.append(f"{img_count} 张视频抽帧图片")

    # Sanitize any accidental huge base64 strings in raw view
    def _strip_b64(obj: Any) -> Any:
        if isinstance(obj, dict):
            res = {}
            for k, v in obj.items():
                if k == "data" and isinstance(v, str) and len(v) > 512:
                    res[k] = f"[BASE64_OMITTED len={len(v)}]"
                elif k == "url" and isinstance(v, str) and v.startswith("data:") and len(v) > 512:
                    res[k] = f"[DATA_URL_OMITTED len={len(v)}]"
                else:
                    res[k] = _strip_b64(v)
            return res
        if isinstance(obj, list):
            return [_strip_b64(x) for x in obj]
        return obj

    return {
        "model": model,
        "prompt_text": "\n\n".join(prompts).strip(),
        "media_summary": media,
        "raw": _strip_b64(req_obj),
    }


def _extract_response_view(res_obj: Any) -> dict[str, Any]:
    if not isinstance(res_obj, dict):
        return {"answer_text": "", "raw_text": "", "thinking": "", "usage": {}, "model_version": "", "raw": res_obj}

    raw_texts: list[str] = []
    thoughts: list[str] = []
    model_version = str(res_obj.get("modelVersion") or res_obj.get("model") or "")
    usage = res_obj.get("usageMetadata") or res_obj.get("usage") or {}

    # 1) Gemini candidates[]
    if isinstance(res_obj.get("candidates"), list):
        for cand in res_obj["candidates"]:
            content = (cand or {}).get("content") or {}
            for part in content.get("parts") or []:
                if not isinstance(part, dict):
                    continue
                if part.get("thought") and part.get("text"):
                    thoughts.append(str(part["text"]))
                elif part.get("text"):
                    raw_texts.append(str(part["text"]))

    # 2) Anthropic content[]
    if isinstance(res_obj.get("content"), list):
        for blk in res_obj["content"]:
            if not isinstance(blk, dict):
                continue
            btype = blk.get("type")
            if btype == "thinking" and blk.get("thinking"):
                thoughts.append(str(blk["thinking"]))
            elif btype == "text" and blk.get("text"):
                raw_texts.append(str(blk["text"]))

    # 3) OpenAI choices[]
    if isinstance(res_obj.get("choices"), list):
        for ch in res_obj["choices"]:
            msg = (ch or {}).get("message") or {}
            if msg.get("reasoning_content"):
                thoughts.append(str(msg["reasoning_content"]))
            if msg.get("content"):
                raw_texts.append(str(msg["content"]))

    raw_joined = "\n\n".join(raw_texts).strip()
    return {
        "answer_text": _unwrap_answer_text(raw_joined),
        "raw_text": raw_joined,
        "thinking": "\n\n".join(thoughts).strip(),
        "usage": usage if isinstance(usage, dict) else {},
        "model_version": model_version,
        "raw": res_obj,
    }


def find_delivery_zip(video_id: str, deliveries_dir: Path, receipts_dir: Path) -> Path | None:
    """Locate the local pi-packaged delivery ZIP for a given video_id."""
    vid = str(video_id or "").strip()
    if not vid:
        return None

    # 1) Direct receipt lookup
    if receipts_dir.is_dir():
        direct = receipts_dir / f"{vid}_receipt.json"
        cands = [direct] if direct.is_file() else []
        cands.extend(p for p in sorted(receipts_dir.glob("*_receipt.json")) if p != direct)
        for p in cands:
            data = read_json_safe(p)
            if not isinstance(data, dict):
                continue
            if str(data.get("video_id") or "") == vid and data.get("output"):
                out_path = Path(str(data["output"]))
                if out_path.is_file():
                    return out_path
                rel_path = deliveries_dir / out_path.name
                if rel_path.is_file():
                    return rel_path

    # 2) Fallback: scan deliveries/*.zip and match by rollout/*/questions.json video_id or filename
    if deliveries_dir.is_dir():
        for zp in sorted(deliveries_dir.glob("*.zip")):
            try:
                with zipfile.ZipFile(zp, "r") as zf:
                    qm = _find_questions_member(zf)
                    if qm:
                        qdoc = json.loads(zf.read(qm).decode("utf-8-sig"))
                        if isinstance(qdoc, dict) and str(qdoc.get("video_id") or "") == vid:
                            return zp
            except Exception:
                continue
    return None


def load_delivery_review(zip_path: Path) -> dict[str, Any]:
    """Read scores.xlsx, compliance audit, and trajectory index from a pi delivery ZIP."""
    if not zip_path.is_file():
        raise ApiError("未找到本地交付包 ZIP", status=404)

    st = zip_path.stat()
    with zipfile.ZipFile(zip_path, "r") as zf:
        xlsx_member = _find_xlsx_member(zf)
        if not xlsx_member:
            raise ApiError("交付包内未找到 scores.xlsx", status=404)

        archive_key = _find_archive_key(zf, xlsx_member)
        inner_zips = [i for i in zf.infolist() if i.filename.endswith("_VideoQA.zip") and "/" not in i.filename]
        qm = _find_questions_member(zf)
        outer_q_bytes = zf.read(qm) if qm else b""
        qdoc = json.loads(outer_q_bytes.decode("utf-8-sig")) if outer_q_bytes else None
        q_lookup = _build_question_lookup(qdoc)
        traj_map = _parse_trajectory_members(zf)
        extra_members = _find_non_sop_members(zf)

        inner_outer_q_match = True
        if inner_zips and outer_q_bytes and inner_zips[0].compress_type == zipfile.ZIP_STORED:
            try:
                with zf.open(inner_zips[0], "r") as stream, zipfile.ZipFile(stream, "r") as izf:
                    if "questions.json" in izf.namelist():
                        inner_outer_q_match = izf.read("questions.json") == outer_q_bytes
            except Exception:
                inner_outer_q_match = True

        xlsx_bytes = zf.read(xlsx_member)
        wb = openpyxl.load_workbook(io.BytesIO(xlsx_bytes), data_only=False)
        detail_sheet_name = "逐题结果" if "逐题结果" in wb.sheetnames else wb.sheetnames[-1]
        ws_detail = wb[detail_sheet_name]
        header_row, cols = _parse_detail_headers(ws_detail)

        detail_rows: list[dict[str, Any]] = []
        all_issues: list[dict[str, Any]] = []
        models_seen: list[str] = []

        for r in range(header_row + 1, ws_detail.max_row + 1):
            model = str(ws_detail.cell(r, cols["model"]).value or "").strip()
            rnd_raw = str(ws_detail.cell(r, cols["round"]).value or "").strip()
            qid = str(ws_detail.cell(r, cols["question_id"]).value or "").strip()
            if not model and not rnd_raw and not qid:
                continue
            rnd = _normalize_round(rnd_raw)
            verdict = str(ws_detail.cell(r, cols["verdict"]).value or "").strip()
            score_raw = ws_detail.cell(r, cols["score"]).value
            evidence = str(ws_detail.cell(r, cols["evidence"]).value or "").strip()
            reason = str(ws_detail.cell(r, cols["reason"]).value or "").strip()
            model_ans_col = ""
            if "model_answer" in cols:
                model_ans_col = str(ws_detail.cell(r, cols["model_answer"]).value or "").strip()

            if model and model not in models_seen:
                models_seen.append(model)

            is_pending, row_issues, norm_score = _evaluate_detail_row(
                r, model, rnd, qid, verdict, score_raw, evidence, reason
            )
            all_issues.extend(row_issues)

            t_entry = traj_map.get((model, rnd, qid))
            q_info = q_lookup.get(qid) or {}
            detail_rows.append({
                "row_index": r,
                "model": model,
                "round": rnd,
                "question_id": qid,
                "verdict": verdict,
                "score": norm_score,
                "score_raw": "" if score_raw is None else str(score_raw),
                "evidence": evidence,
                "reason": reason,
                "model_answer_col": model_ans_col,
                "is_pending": is_pending,
                "issues": row_issues,
                "has_trajectory": t_entry is not None,
                "question_text": q_info.get("question_text", ""),
                "answer_text": q_info.get("answer_text", ""),
                "query_time_sec": q_info.get("query_time_sec"),
            })

        summary_rows = _compute_summary_rows(detail_rows)
        model_coverage = _compute_model_coverage(detail_rows, traj_map)

        # Build trajectory index ordered nicely by model, round, qid
        traj_index: list[dict[str, Any]] = []
        for (model, rnd, qid), tinfo in sorted(traj_map.items()):
            q_info = q_lookup.get(qid) or {}
            traj_index.append({
                "model": model,
                "round": rnd,
                "question_id": qid,
                "has_request": "request_member" in tinfo,
                "has_response": "response_member" in tinfo,
                "request_member": tinfo.get("request_member", ""),
                "response_member": tinfo.get("response_member", ""),
                "question_text": q_info.get("question_text", ""),
                "answer_text": q_info.get("answer_text", ""),
                "query_time_sec": q_info.get("query_time_sec"),
            })

        pending_rows = sum(1 for r in detail_rows if r["is_pending"])
        correct_rows = sum(1 for r in detail_rows if r["verdict"] == "正确" and r["score"] == 1)
        incorrect_rows = sum(1 for r in detail_rows if r["verdict"] == "错误" and r["score"] == 0)

        scores_cache_ok, scores_cache_detail = _check_scores_cache_ok(xlsx_bytes, summary_rows)
        standard_zip_name, is_standard_name = compute_standard_delivery_filename(
            qdoc,
            current_name=zip_path.name,
        )
        compliant = pending_rows == 0 and len(detail_rows) > 0
        needs_packaging = (
            (standard_zip_name is not None and not is_standard_name)
            or (not scores_cache_ok)
            or bool(extra_members)
            or (not inner_outer_q_match)
        )
        audit_ready = (
            compliant
            and scores_cache_ok
            and (is_standard_name or standard_zip_name is None)
            and not extra_members
            and inner_outer_q_match
        )

        return {
            "ok": True,
            "meta": {
                "zip_name": zip_path.name,
                "zip_path": str(zip_path),
                "zip_size": st.st_size,
                "zip_mtime": _fmt_mtime(st.st_mtime),
                "zip_mtime_ts": st.st_mtime,
                "archive_key": archive_key,
                "xlsx_member": xlsx_member,
                "inner_zip_name": inner_zips[0].filename if inner_zips else "",
                "inner_zip_size": inner_zips[0].file_size if inner_zips else 0,
                "has_qc_report": "qc-report.md" in zf.namelist(),
                "video_id": str((qdoc or {}).get("video_id") or ""),
                "video_category": str((qdoc or {}).get("video_category") or ""),
                "video_title": str((qdoc or {}).get("video_title") or ""),
                "duration_sec": (qdoc or {}).get("duration_sec"),
                "standard_zip_name": standard_zip_name or zip_path.name,
                "is_standard_name": is_standard_name,
            },
            "compliance": {
                "compliant": compliant,
                "total_rows": len(detail_rows),
                "pending_count": pending_rows,
                "correct_count": correct_rows,
                "incorrect_count": incorrect_rows,
                "issues": all_issues,
                "model_coverage": model_coverage,
            },
            "audit": {
                "scores_cache_ok": scores_cache_ok,
                "scores_cache_detail": scores_cache_detail,
                "is_standard_name": is_standard_name,
                "standard_zip_name": standard_zip_name or zip_path.name,
                "extra_members": extra_members,
                "inner_outer_questions_match": inner_outer_q_match,
                "needs_packaging": needs_packaging,
                "audit_ready": audit_ready,
            },
            "excel": {
                "sheet_names": wb.sheetnames,
                "detail_sheet": detail_sheet_name,
                "header_row": header_row,
                "models": models_seen,
                "evidence_options": list(EVIDENCE_OPTIONS),
                "summary_rows": summary_rows,
                "detail_rows": detail_rows,
            },
            "trajectories": {
                "count": len(traj_index),
                "items": traj_index,
            },
        }


def _round_num_int(rnd: str, fallback: int) -> int:
    m = re.search(r"(\d+)", str(rnd or ""))
    return int(m.group(1)) if m else fallback


def _build_delivery_model_rounds(
    summary_rows: list[dict[str, Any]],
    traj_items: list[dict[str, Any]],
) -> dict[str, list[dict[str, Any]]]:
    """Build per-model round stats from scores.xlsx summary + rollout trajectories."""
    traj_counts: dict[tuple[str, str], int] = {}
    models_order: list[str] = []
    for s in summary_rows:
        m = str(s.get("model") or "").strip()
        if m and m not in models_order:
            models_order.append(m)
    for t in traj_items:
        m = str(t.get("model") or "").strip()
        r = str(t.get("round") or "").strip()
        if m and m not in models_order:
            models_order.append(m)
        if m and r:
            key = (m, r)
            if t.get("has_request") and t.get("has_response"):
                traj_counts[key] = traj_counts.get(key, 0) + 1

    by_model_round: dict[str, dict[str, dict[str, Any]]] = {m: {} for m in models_order}
    for s in summary_rows:
        m = str(s.get("model") or "").strip()
        r = str(s.get("round") or "").strip()
        if not m or not r:
            continue
        expected = int(s.get("expected") or 0)
        scored = int(s.get("scored") or 0)
        correct = int(s.get("correct") or 0)
        incorrect = max(0, scored - correct)
        ungraded = max(0, expected - scored)
        pending_audit = int(s.get("pending") or 0)
        by_model_round[m][r] = {
            "round": _round_num_int(r, len(by_model_round[m]) + 1),
            "round_name": r,
            "total": expected,
            "correct": correct,
            "incorrect": incorrect,
            "ungraded": ungraded,
            "running": 0,
            "error": 0,
            "pending": 0,
            "done": scored,
            "accuracy_pct": s.get("accuracy_pct"),
            "pending_audit": pending_audit,
            "trajectory_pairs": traj_counts.get((m, r), 0),
            "source": "delivery_zip",
        }

    # Include any model/round that exists only in rollout trajectories
    for (m, r), cnt in sorted(traj_counts.items()):
        if r not in by_model_round.setdefault(m, {}):
            by_model_round[m][r] = {
                "round": _round_num_int(r, len(by_model_round[m]) + 1),
                "round_name": r,
                "total": cnt,
                "correct": 0,
                "incorrect": 0,
                "ungraded": cnt,
                "running": 0,
                "error": 0,
                "pending": 0,
                "done": cnt,
                "accuracy_pct": None,
                "pending_audit": 0,
                "trajectory_pairs": cnt,
                "source": "delivery_zip",
            }

    out: dict[str, list[dict[str, Any]]] = {}
    for m in models_order:
        rlist = sorted(by_model_round.get(m, {}).values(), key=lambda x: (x["round"], x["round_name"]))
        if rlist:
            out[m] = rlist
    return out


def inspect_delivery_summary(zip_path: Path) -> dict[str, Any] | None:
    """Fast cached compliance summary for the dashboard overview list."""
    if not zip_path.is_file():
        return None
    st = zip_path.stat()
    cache_key = (str(zip_path.resolve()), st.st_mtime, st.st_size)
    with _SUMMARY_CACHE_LOCK:
        cached = _SUMMARY_CACHE.get(cache_key)
        if cached is not None:
            return dict(cached)
    try:
        full = load_delivery_review(zip_path)
    except Exception:
        return None
    comp = full["compliance"]
    meta = full["meta"]
    model_rounds = _build_delivery_model_rounds(
        full["excel"].get("summary_rows") or [],
        full["trajectories"].get("items") or [],
    )
    summary = {
        "zip_name": meta["zip_name"],
        "zip_size": meta["zip_size"],
        "zip_mtime": meta["zip_mtime"],
        "zip_mtime_ts": meta["zip_mtime_ts"],
        "archive_key": meta["archive_key"],
        "total_rows": comp["total_rows"],
        "pending_count": comp["pending_count"],
        "correct_count": comp["correct_count"],
        "incorrect_count": comp["incorrect_count"],
        "compliant": comp["compliant"],
        "models": full["excel"]["models"],
        "model_rounds": model_rounds,
        "models_with_two_rounds": comp.get("model_coverage", {}).get("models_with_two_rounds", []),
        "meets_new_multi_model_rule": bool(comp.get("model_coverage", {}).get("meets_new_multi_model_rule", False)),
        "trajectory_count": full["trajectories"]["count"],
    }
    with _SUMMARY_CACHE_LOCK:
        _SUMMARY_CACHE[cache_key] = summary
    return dict(summary)


def load_trajectory_detail(zip_path: Path, model: str, round_name: str, question_id: str) -> dict[str, Any]:
    """Load one (model, round, question_id) request & response JSON pair + reference Q&A."""
    if not zip_path.is_file():
        raise ApiError("未找到本地交付包 ZIP", status=404)
    norm_round = _normalize_round(round_name)
    with zipfile.ZipFile(zip_path, "r") as zf:
        traj_map = _parse_trajectory_members(zf)
        tinfo = traj_map.get((model, norm_round, question_id))
        if not tinfo:
            raise ApiError(f"未找到轨迹：{model} / {norm_round} / {question_id}", status=404)

        qm = _find_questions_member(zf)
        qdoc = json.loads(zf.read(qm).decode("utf-8-sig")) if qm else None
        q_lookup = _build_question_lookup(qdoc)
        q_info = q_lookup.get(question_id) or {}

        req_obj = None
        res_obj = None
        if "request_member" in tinfo:
            req_obj = json.loads(zf.read(tinfo["request_member"]).decode("utf-8-sig"))
        if "response_member" in tinfo:
            res_obj = json.loads(zf.read(tinfo["response_member"]).decode("utf-8-sig"))

        return {
            "ok": True,
            "model": model,
            "round": norm_round,
            "question_id": question_id,
            "request_member": tinfo.get("request_member", ""),
            "response_member": tinfo.get("response_member", ""),
            "reference": q_info,
            "request": _extract_request_view(req_obj),
            "response": _extract_response_view(res_obj),
        }


def update_delivery_scores(zip_path: Path, updates: list[dict[str, Any]]) -> dict[str, Any]:
    """Apply human edits to scores.xlsx and atomically rewrite the delivery ZIP with backup."""
    if not zip_path.is_file():
        raise ApiError("未找到本地交付包 ZIP", status=404)
    if not isinstance(updates, list) or not updates:
        raise ApiError("updates 必须是非空数组", status=400)

    with _ZIP_WRITE_LOCK:
        with zipfile.ZipFile(zip_path, "r") as zf:
            xlsx_member = _find_xlsx_member(zf)
            if not xlsx_member:
                raise ApiError("交付包内未找到 scores.xlsx", status=404)
            wb = openpyxl.load_workbook(io.BytesIO(zf.read(xlsx_member)), data_only=False)

        detail_sheet_name = "逐题结果" if "逐题结果" in wb.sheetnames else wb.sheetnames[-1]
        ws_detail = wb[detail_sheet_name]
        header_row, cols = _parse_detail_headers(ws_detail)

        applied = 0
        for item in updates:
            if not isinstance(item, dict):
                raise ApiError("updates 元素必须是对象", status=400)
            try:
                r_idx = int(item["row_index"])
            except (KeyError, TypeError, ValueError) as exc:
                raise ApiError("每条更新必须包含有效的整数 row_index", status=400) from exc
            if r_idx <= header_row or r_idx > ws_detail.max_row:
                raise ApiError(f"row_index 越界：{r_idx}", status=400)

            if "verdict" in item:
                verdict = str(item.get("verdict") or "").strip()
                if verdict in ("正确", "通过", "pass", "correct", "1"):
                    verdict = "正确"
                    score_val: int | None = 1
                elif verdict in ("错误", "不通过", "fail", "incorrect", "0"):
                    verdict = "错误"
                    score_val = 0
                elif verdict == "":
                    score_val = None
                else:
                    raise ApiError(f"第 {r_idx} 行判定无效：{verdict}（请填「正确」或「错误」）", status=400)
                ws_detail.cell(r_idx, cols["verdict"]).value = verdict
                ws_detail.cell(r_idx, cols["score"]).value = score_val

            if "evidence" in item:
                ws_detail.cell(r_idx, cols["evidence"]).value = str(item.get("evidence") or "").strip()

            if "reason" in item:
                ws_detail.cell(r_idx, cols["reason"]).value = str(item.get("reason") or "").strip()

            applied += 1

        raw_buf = io.BytesIO()
        wb.save(raw_buf)
        # Inject live COUNTIFS/IF formulas and exact OOXML <v> cache values so both
        # Excel and openpyxl(data_only=True) (used by sop_audit.py / deliver.py audit) pass cleanly.
        new_xlsx_bytes = _inject_summary_formulas_and_cache_bytes(
            raw_buf.getvalue(),
            summary_sheet="汇总",
            detail_sheet=detail_sheet_name,
        )

        # Verify saved workbook reloads cleanly in BOTH formula and data_only modes before touching the ZIP
        wb_chk_f = openpyxl.load_workbook(io.BytesIO(new_xlsx_bytes), read_only=True, data_only=False)
        wb_chk_f.close()
        wb_chk_v = openpyxl.load_workbook(io.BytesIO(new_xlsx_bytes), read_only=True, data_only=True)
        wb_chk_v.close()

        # Create backup in deliveries/.backups/ (keep latest 3 backups per file)
        backup_dir = zip_path.parent / ".backups"
        backup_dir.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        backup_path = backup_dir / f"{zip_path.stem}.{stamp}.bak.zip"
        shutil.copy2(zip_path, backup_path)
        old_baks = sorted(backup_dir.glob(f"{zip_path.stem}.*.bak.zip"))
        for obsolete in old_baks[:-3]:
            obsolete.unlink(missing_ok=True)

        # Stream-rewrite outer ZIP preserving exact compress_type and byte-identical inner _VideoQA.zip
        tmp_zip = zip_path.with_name(f".{zip_path.name}.tmp.{os.getpid()}.{int(time.time()*1000)}")
        try:
            with zipfile.ZipFile(zip_path, "r") as zin, zipfile.ZipFile(tmp_zip, "w", allowZip64=True) as zout:
                for info in zin.infolist():
                    new_info = zipfile.ZipInfo(filename=info.filename, date_time=info.date_time)
                    new_info.compress_type = info.compress_type
                    new_info.external_attr = info.external_attr
                    if info.filename == xlsx_member:
                        new_info.date_time = time.localtime(time.time())[:6]
                        zout.writestr(new_info, new_xlsx_bytes, compress_type=info.compress_type)
                    else:
                        with zin.open(info, "r") as src, zout.open(new_info, "w") as dst:
                            shutil.copyfileobj(src, dst, length=1024 * 1024)

            # Integrity check on rewritten ZIP before atomic swap
            with zipfile.ZipFile(tmp_zip, "r") as zchk:
                if xlsx_member not in zchk.namelist():
                    raise RuntimeError("重写后的 ZIP 缺少 scores.xlsx")
                chk_bytes = zchk.read(xlsx_member)
                wb_c1 = openpyxl.load_workbook(io.BytesIO(chk_bytes), read_only=True, data_only=False)
                wb_c1.close()
                wb_c2 = openpyxl.load_workbook(io.BytesIO(chk_bytes), read_only=True, data_only=True)
                wb_c2.close()

            os.replace(tmp_zip, zip_path)
        except Exception:
            tmp_zip.unlink(missing_ok=True)
            raise

    # Clear summary cache entries for this file
    resolved = str(zip_path.resolve())
    with _SUMMARY_CACHE_LOCK:
        for k in [k for k in _SUMMARY_CACHE if k[0] == resolved]:
            _SUMMARY_CACHE.pop(k, None)

    fresh = load_delivery_review(zip_path)
    fresh["applied_updates"] = applied
    fresh["backup_path"] = str(backup_path)
    return fresh


def _clear_summary_cache_for(paths: list[Path]) -> None:
    targets = {str(p.resolve()) for p in paths if p is not None}
    with _SUMMARY_CACHE_LOCK:
        for k in [k for k in _SUMMARY_CACHE if k[0] in targets]:
            _SUMMARY_CACHE.pop(k, None)


def _sync_delivery_receipts(
    receipts_dir: Path | None,
    *,
    video_id: str,
    old_zip: Path,
    new_zip: Path,
    qdoc: dict[str, Any] | None = None,
    archive_key: str = "",
    status: str | None = None,
) -> None:
    """Keep delivery_receipts/*_receipt.json output path synced after packaging/renaming."""
    if not receipts_dir or not receipts_dir.is_dir():
        return
    vid = str(video_id or (qdoc or {}).get("video_id") or "").strip()
    old_names = {old_zip.name, str(old_zip), str(old_zip.resolve())}
    updated_any = False

    for rfile in sorted(receipts_dir.glob("*_receipt.json")):
        rdata = read_json_safe(rfile)
        if not isinstance(rdata, dict):
            continue
        out_str = str(rdata.get("output") or "")
        out_name = Path(out_str).name if out_str else ""
        matched = (vid and str(rdata.get("video_id") or "") == vid) or (
            out_str in old_names or out_name == old_zip.name
        )
        if not matched:
            continue
        rdata["output"] = str(new_zip.resolve())
        if qdoc and qdoc.get("video_title"):
            rdata["video_title"] = str(qdoc["video_title"])
        if archive_key:
            rdata["archive_key"] = archive_key
        if status:
            rdata["status"] = status
        atomic_write_json(rfile, rdata)
        updated_any = True

    if not updated_any and vid:
        safe_vid = re.sub(r"[^A-Za-z0-9._-]", "_", vid)
        rfile = receipts_dir / f"{safe_vid}_receipt.json"
        rdata = {
            "video_id": vid,
            "video_title": str((qdoc or {}).get("video_title") or vid),
            "archive_key": archive_key,
            "output": str(new_zip.resolve()),
            "status": status or "待上传云盘",
        }
        atomic_write_json(rfile, rdata)


def package_delivery_zip(
    zip_path: Path,
    *,
    deliveries_dir: Path | None = None,
    receipts_dir: Path | None = None,
    video_id: str = "",
    standardize_name: bool = True,
    clean_extra_members: bool = True,
    date_mmdd: str | None = None,
) -> dict[str, Any]:
    """Ensure a delivery ZIP is SOP-audit-ready and cleanly packaged for Google Drive delivery.

    Operations (atomic, with backup in deliveries/.backups/):
    1. Injects/repairs live COUNTIFS/IF formulas and exact OOXML <v> cache values in scores.xlsx
       so openpyxl(..., data_only=True) and `deliver.py audit` pass cleanly.
    2. Removes stray non-SOP members (e.g., rollout/<key>/qc/*) after archiving them safely into
       receipts_dir/<vid>_qc/ so `sop_audit` 目录及实例归属 passes.
    3. Ensures rollout/<key>/questions.json matches inner *_VideoQA.zip questions.json byte-for-byte
       (raises 400 if semantically different).
    4. Standardizes outer filename to SOP group rule `{category}_{title}_{MMDD}.zip` when requested
       and current filename does not already satisfy the rule, updating delivery_receipts accordingly.
    """
    if not zip_path.is_file():
        raise ApiError("未找到本地交付包 ZIP", status=404)

    out_dir = deliveries_dir or zip_path.parent
    out_dir.mkdir(parents=True, exist_ok=True)
    original_name = zip_path.name
    backup_path: Path | None = None
    removed_members: list[str] = []
    cache_repaired = False
    questions_resynced = False

    with _ZIP_WRITE_LOCK:
        # Read current inspection & audit state
        review = load_delivery_review(zip_path)
        meta = review["meta"]
        audit = review["audit"]
        xlsx_member = meta["xlsx_member"]
        archive_key = meta["archive_key"]

        with zipfile.ZipFile(zip_path, "r") as zf:
            qm = _find_questions_member(zf)
            outer_q_bytes = zf.read(qm) if qm else b""
            qdoc = json.loads(outer_q_bytes.decode("utf-8-sig")) if outer_q_bytes else None
            xlsx_bytes = zf.read(xlsx_member)
            inner_zips = [i for i in zf.infolist() if i.filename.endswith("_VideoQA.zip") and "/" not in i.filename]
            extra_members = _find_non_sop_members(zf) if clean_extra_members else []

            # Verify inner vs outer questions.json byte parity
            replacement_outer_q: bytes | None = None
            if inner_zips and qm:
                with zf.open(inner_zips[0], "r") as stream, zipfile.ZipFile(stream, "r") as izf:
                    if "questions.json" in izf.namelist():
                        inner_q_bytes = izf.read("questions.json")
                        if inner_q_bytes != outer_q_bytes:
                            if json.loads(inner_q_bytes.decode("utf-8-sig")) == qdoc:
                                replacement_outer_q = inner_q_bytes
                                questions_resynced = True
                            else:
                                raise ApiError(
                                    "打包拦截：内包 *_VideoQA.zip 与 rollout/*/questions.json 题目内容不一致，请先在编辑侧边栏保存同步。",
                                    status=400,
                                )

        recommended_name, already_std = compute_standard_delivery_filename(
            qdoc,
            current_name=zip_path.name,
            date_mmdd=date_mmdd,
        )
        if standardize_name and recommended_name and not already_std:
            target_path = out_dir / recommended_name
        else:
            target_path = zip_path

        new_xlsx_bytes: bytes | None = None
        if not audit["scores_cache_ok"]:
            new_xlsx_bytes = _inject_summary_formulas_and_cache_bytes(
                xlsx_bytes,
                summary_sheet="汇总",
                detail_sheet=review["excel"].get("detail_sheet"),
            )
            wb_c1 = openpyxl.load_workbook(io.BytesIO(new_xlsx_bytes), read_only=True, data_only=False)
            wb_c1.close()
            wb_c2 = openpyxl.load_workbook(io.BytesIO(new_xlsx_bytes), read_only=True, data_only=True)
            wb_c2.close()
            cache_repaired = True

        need_rewrite = bool(
            cache_repaired
            or extra_members
            or replacement_outer_q is not None
            or (target_path.resolve() != zip_path.resolve())
        )

        if need_rewrite:
            # Backup original ZIP before modifying or renaming
            backup_dir = out_dir / ".backups"
            backup_dir.mkdir(parents=True, exist_ok=True)
            stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
            backup_path = backup_dir / f"{zip_path.stem}.{stamp}.bak.zip"
            shutil.copy2(zip_path, backup_path)
            old_baks = sorted(backup_dir.glob(f"{zip_path.stem}.*.bak.zip"))
            for obsolete in old_baks[:-3]:
                obsolete.unlink(missing_ok=True)

            # Archive any extra QC metadata files safely into receipts_dir/<vid>_qc before removing from ZIP
            eff_vid = str(video_id or meta.get("video_id") or "").strip()
            if extra_members and receipts_dir and eff_vid:
                safe_vid = re.sub(r"[^A-Za-z0-9._-]", "_", eff_vid)
                qc_archive_dir = receipts_dir / f"{safe_vid}_qc"
                qc_archive_dir.mkdir(parents=True, exist_ok=True)
                with zipfile.ZipFile(zip_path, "r") as zin_qc:
                    for em in extra_members:
                        fname = Path(em).name
                        if fname:
                            (qc_archive_dir / fname).write_bytes(zin_qc.read(em))

            extra_set = set(extra_members)
            tmp_zip = target_path.with_name(f".{target_path.name}.pkg.tmp.{os.getpid()}.{int(time.time()*1000)}")
            try:
                with zipfile.ZipFile(zip_path, "r") as zin, zipfile.ZipFile(tmp_zip, "w", allowZip64=True) as zout:
                    for info in zin.infolist():
                        if info.filename in extra_set:
                            removed_members.append(info.filename)
                            continue
                        new_info = zipfile.ZipInfo(filename=info.filename, date_time=info.date_time)
                        new_info.compress_type = info.compress_type
                        new_info.external_attr = info.external_attr
                        if info.filename == xlsx_member and new_xlsx_bytes is not None:
                            new_info.date_time = time.localtime(time.time())[:6]
                            zout.writestr(new_info, new_xlsx_bytes, compress_type=info.compress_type)
                        elif qm and info.filename == qm and replacement_outer_q is not None:
                            new_info.date_time = time.localtime(time.time())[:6]
                            zout.writestr(new_info, replacement_outer_q, compress_type=info.compress_type)
                        else:
                            with zin.open(info, "r") as src, zout.open(new_info, "w") as dst:
                                shutil.copyfileobj(src, dst, length=1024 * 1024)

                # Verify packaged ZIP integrity & scores.xlsx data_only=True readability
                with zipfile.ZipFile(tmp_zip, "r") as zchk:
                    if xlsx_member not in zchk.namelist():
                        raise RuntimeError("打包后的 ZIP 缺少 scores.xlsx")
                    chk_bytes = zchk.read(xlsx_member)
                    wb_chk1 = openpyxl.load_workbook(io.BytesIO(chk_bytes), read_only=True, data_only=False)
                    wb_chk1.close()
                    wb_chk2 = openpyxl.load_workbook(io.BytesIO(chk_bytes), read_only=True, data_only=True)
                    wb_chk2.close()

                os.replace(tmp_zip, target_path)
            except Exception:
                tmp_zip.unlink(missing_ok=True)
                raise

            if target_path.resolve() != zip_path.resolve() and zip_path.is_file():
                zip_path.unlink(missing_ok=True)

            _sync_delivery_receipts(
                receipts_dir,
                video_id=eff_vid,
                old_zip=zip_path,
                new_zip=target_path,
                qdoc=qdoc,
                archive_key=archive_key,
            )
            _clear_summary_cache_for([zip_path, target_path])

    fresh = load_delivery_review(target_path)
    return {
        "ok": True,
        "zip_path": str(target_path),
        "zip_name": target_path.name,
        "original_zip_name": original_name,
        "renamed": target_path.name != original_name,
        "cache_repaired": cache_repaired,
        "questions_resynced": questions_resynced,
        "cleaned_members": removed_members,
        "backup_path": str(backup_path) if backup_path else "",
        "audit": fresh["audit"],
        "compliance": fresh["compliance"],
        "meta": fresh["meta"],
    }


def upload_delivery_to_gdrive(
    zip_path: Path,
    *,
    project_root: Path,
    deliveries_dir: Path | None = None,
    receipts_dir: Path | None = None,
    video_id: str = "",
    notify_feishu: bool = True,
    note: str = "",
    auto_package: bool = True,
    standardize_name: bool = True,
    clean_extra_members: bool = True,
) -> dict[str, Any]:
    """Run strict compliance gate, package to SOP-audit-ready ZIP, then upload to Google Drive."""
    review = load_delivery_review(zip_path)
    comp = review["compliance"]
    if not comp["compliant"] or comp["pending_count"] > 0:
        raise ApiError(
            f"合规拦截：当前交付包仍有 {comp['pending_count']} 条待审核或不合规记录，禁止上传 Google 云盘！请先逐条审核并保存。",
            status=400,
            extra={"compliance": comp},
        )

    pkg_info: dict[str, Any] | None = None
    upload_zip = zip_path
    if auto_package:
        pkg_info = package_delivery_zip(
            zip_path,
            deliveries_dir=deliveries_dir or zip_path.parent,
            receipts_dir=receipts_dir,
            video_id=video_id,
            standardize_name=standardize_name,
            clean_extra_members=clean_extra_members,
        )
        upload_zip = Path(pkg_info["zip_path"])

    script = project_root / "scripts" / "upload_delivery_gdrive.sh"
    if not script.is_file():
        raise ApiError(f"上传脚本不存在：{script}", status=500)

    cmd = ["bash", str(script)]
    cmd.append("--notify-feishu" if notify_feishu else "--no-notify-feishu")
    effective_note = note.strip()
    if effective_note and pkg_info and pkg_info.get("renamed"):
        effective_note = effective_note.replace(pkg_info["original_zip_name"], upload_zip.name)
    if effective_note:
        cmd.extend(["--note", effective_note])
    cmd.append(str(upload_zip))

    try:
        res = subprocess.run(
            cmd,
            cwd=str(project_root),
            capture_output=True,
            text=True,
            timeout=300,
        )
    except subprocess.TimeoutExpired as exc:
        raise ApiError("上传 Google 云盘超时（超过 300 秒）", status=504) from exc

    combined = ((res.stdout or "") + "\n" + (res.stderr or "")).strip()
    if res.returncode != 0:
        tail = "\n".join(combined.splitlines()[-12:])
        raise ApiError(f"上传 Google 云盘失败（exit {res.returncode}）：{tail}", status=502)

    drive_link = ""
    folder_link = ""
    for line in combined.splitlines():
        m_file = re.search(r"Drive link \(.+\):\s*(https://\S+)", line)
        if m_file:
            drive_link = m_file.group(1).strip()
        m_folder = re.search(r"Drive folder link \(.+\):\s*(https://\S+)", line)
        if m_folder:
            folder_link = m_folder.group(1).strip()

    return {
        "ok": True,
        "zip_name": upload_zip.name,
        "zip_path": str(upload_zip),
        "original_zip_name": pkg_info["original_zip_name"] if pkg_info else upload_zip.name,
        "renamed": bool(pkg_info and pkg_info.get("renamed")),
        "cache_repaired": bool(pkg_info and pkg_info.get("cache_repaired")),
        "cleaned_members": list(pkg_info.get("cleaned_members") or []) if pkg_info else [],
        "audit": pkg_info["audit"] if pkg_info else review.get("audit"),
        "drive_link": drive_link,
        "folder_link": folder_link,
        "notified_feishu": notify_feishu,
        "output_tail": "\n".join(combined.splitlines()[-15:]),
    }
