#!/usr/bin/env python3
"""Inject exact cached <v> values into formula cells of an openpyxl-saved .xlsx workbook.

Usage as library:
    from inject_xlsx_cache import inject_summary_formulas_and_cache
    inject_summary_formulas_and_cache(xlsx_path, summary_sheet_name="汇总")

This preserves live COUNTIFS/IF formulas in the `汇总` sheet while populating exact
OOXML <v> cache values so both Excel and openpyxl(data_only=True) (used by sop_audit.py)
read identical calculated numbers and strings without requiring Windows Excel COM.
"""
from __future__ import annotations

import shutil
import tempfile
import xml.etree.ElementTree as ET
from pathlib import Path
from zipfile import ZipFile, ZIP_DEFLATED

import openpyxl

NS_MAIN = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
NS_REL = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
ET.register_namespace("", NS_MAIN)


def _find_sheet_xml_path(z: ZipFile, sheet_name: str) -> str:
    wb_root = ET.fromstring(z.read("xl/workbook.xml"))
    rels_root = ET.fromstring(z.read("xl/_rels/workbook.xml.rels"))
    rel_map = {el.attrib["Id"]: el.attrib["Target"] for el in rels_root}
    for sh in wb_root.findall(f".//{{{NS_MAIN}}}sheet"):
        if sh.attrib.get("name") == sheet_name:
            rid = sh.attrib.get(f"{{{NS_REL}}}id")
            target = rel_map[rid].lstrip("/")
            return target if target.startswith("xl/") else f"xl/{target}"
    raise KeyError(f"Worksheet not found in workbook: {sheet_name}")


def inject_summary_formulas_and_cache(
    xlsx_path: str | Path,
    *,
    summary_sheet: str = "汇总",
    detail_sheet: str = "逐题结果",
) -> dict[tuple[str, str], dict]:
    """Rewrite 汇总 rows with live COUNTIFS/IF formulas AND exact OOXML <v> cached values."""
    xlsx_path = Path(xlsx_path)
    wb = openpyxl.load_workbook(xlsx_path, data_only=False)
    ws_det = wb[detail_sheet]
    ws_sum = wb[summary_sheet]

    # Locate detail header row and data range
    det_hdr_row = None
    det_headers = []
    for r in range(1, 15):
        vals = [ws_det.cell(r, c).value for c in range(1, ws_det.max_column + 1)]
        if "模型" in vals and "轮次" in vals:
            det_hdr_row = r
            det_headers = vals
            break
    if det_hdr_row is None:
        raise ValueError("Cannot find header row in 逐题结果")

    det_start = det_hdr_row + 1
    det_end = det_start - 1
    stats: dict[tuple[str, str], dict] = {}
    col_model = det_headers.index("模型") + 1
    col_round = det_headers.index("轮次") + 1
    col_verdict = det_headers.index("判定") + 1
    col_score = det_headers.index("得分") + 1

    for r in range(det_start, ws_det.max_row + 1):
        m = ws_det.cell(r, col_model).value
        rnd = ws_det.cell(r, col_round).value
        if not m or not rnd:
            continue
        det_end = r
        s = stats.setdefault((str(m), str(rnd)), {"total": 0, "scored": 0, "correct": 0})
        s["total"] += 1
        sc = ws_det.cell(r, col_score).value
        if sc in (0, 1, "0", "1"):
            s["scored"] += 1
            if int(sc) == 1:
                s["correct"] += 1

    col_m_let = openpyxl.utils.get_column_letter(col_model)
    col_r_let = openpyxl.utils.get_column_letter(col_round)
    col_s_let = openpyxl.utils.get_column_letter(col_score)

    # Locate summary header row
    sum_hdr_row = None
    sum_headers = []
    for r in range(1, 15):
        vals = [ws_sum.cell(r, c).value for c in range(1, ws_sum.max_column + 1)]
        if "模型" in vals and "轮次" in vals:
            sum_hdr_row = r
            sum_headers = vals
            break
    if sum_hdr_row is None:
        raise ValueError("Cannot find header row in 汇总")

    def col_idx(names: tuple[str, ...]) -> int | None:
        for n in names:
            if n in sum_headers:
                return sum_headers.index(n) + 1
        return None

    c_mod = col_idx(("模型",))
    c_rnd = col_idx(("轮次",))
    c_exp = col_idx(("应评作答项", "应评项数"))
    c_cor = col_idx(("正确项数", "正确数", "正确题数"))
    c_sco = col_idx(("已评分项数", "已评分题数", "已评分实例"))
    c_acc = col_idx(("逐题正确率", "正确率"))
    c_all = col_idx(("整轮全对", "本轮是否全对", "本轮全对"))
    c_nxt = col_idx(("下一步",))

    # Determine per-model consecutive failure state for 下一步
    by_model: dict[str, list[tuple[str, dict]]] = {}
    for r in range(sum_hdr_row + 1, ws_sum.max_row + 1):
        m = ws_sum.cell(r, c_mod).value
        rnd = ws_sum.cell(r, c_rnd).value
        if m and rnd and (str(m), str(rnd)) in stats:
            by_model.setdefault(str(m), []).append((str(rnd), stats[(str(m), str(rnd))]))

    cache_values: dict[str, tuple[str, str]] = {}  # coord -> (type: "n"|"str", serialized_value)
    for r in range(sum_hdr_row + 1, ws_sum.max_row + 1):
        m = ws_sum.cell(r, c_mod).value
        rnd = ws_sum.cell(r, c_rnd).value
        if not m or not rnd or (str(m), str(rnd)) not in stats:
            continue
        st = stats[(str(m), str(rnd))]
        total, scored, correct = st["total"], st["scored"], st["correct"]
        acc = correct / scored if scored else 0.0
        all_pass = "待评完" if scored != total else ("是" if correct == total else "否")

        # Write live formulas
        a_ref = f"{openpyxl.utils.get_column_letter(c_mod)}{r}"
        b_ref = f"{openpyxl.utils.get_column_letter(c_rnd)}{r}"
        c_ref = f"{openpyxl.utils.get_column_letter(c_exp)}{r}"
        d_ref = f"{openpyxl.utils.get_column_letter(c_cor)}{r}"
        e_ref = f"{openpyxl.utils.get_column_letter(c_sco)}{r}"

        ws_sum.cell(r, c_exp).value = total
        ws_sum.cell(r, c_cor).value = (
            f"=COUNTIFS('{detail_sheet}'!${col_m_let}${det_start}:${col_m_let}${det_end},{a_ref},"
            f"'{detail_sheet}'!${col_r_let}${det_start}:${col_r_let}${det_end},{b_ref},"
            f"'{detail_sheet}'!${col_s_let}${det_start}:${col_s_let}${det_end},1)"
        )
        ws_sum.cell(r, c_sco).value = (
            f"=COUNTIFS('{detail_sheet}'!${col_m_let}${det_start}:${col_m_let}${det_end},{a_ref},"
            f"'{detail_sheet}'!${col_r_let}${det_start}:${col_r_let}${det_end},{b_ref},"
            f"'{detail_sheet}'!${col_s_let}${det_start}:${col_s_let}${det_end},\"<>\")"
        )
        ws_sum.cell(r, c_acc).value = f'=IF({e_ref}=0,"",{d_ref}/{e_ref})'
        ws_sum.cell(r, c_all).value = f'=IF({e_ref}<>{c_ref},"待评完",IF({d_ref}={c_ref},"是","否"))'

        cache_values[d_ref] = ("n", str(correct))
        cache_values[e_ref] = ("n", str(scored))
        cache_values[f"{openpyxl.utils.get_column_letter(c_acc)}{r}"] = ("n", repr(acc))
        cache_values[f"{openpyxl.utils.get_column_letter(c_all)}{r}"] = ("str", all_pass)

        if c_nxt is not None:
            # Check if this model already has 2 consecutive non-all-pass rounds up to this round
            m_rounds = by_model.get(str(m), [])
            idx = [x[0] for x in m_rounds].index(str(rnd))
            if scored != total:
                nxt_label = "补齐评分/复核"
            elif idx >= 1 and m_rounds[idx - 1][1]["correct"] < m_rounds[idx - 1][1]["total"] and correct < total:
                nxt_label = "可提前停止"
            elif idx == 0 and correct < total and len(m_rounds) >= 2 and m_rounds[1][1]["correct"] < m_rounds[1][1]["total"]:
                nxt_label = "继续下一轮"
            else:
                nxt_label = "继续下一轮"
            ws_sum.cell(r, c_nxt).value = nxt_label

    wb.save(xlsx_path)

    # Inject <v> cached values directly into summary worksheet XML
    with tempfile.NamedTemporaryFile(suffix=".xlsx", delete=False, dir=xlsx_path.parent) as tmp:
        tmp_path = Path(tmp.name)

    with ZipFile(xlsx_path, "r") as zin:
        target_xml = _find_sheet_xml_path(zin, summary_sheet)
        root = ET.fromstring(zin.read(target_xml))
        for cell in root.findall(f".//{{{NS_MAIN}}}c"):
            coord = cell.attrib.get("r")
            if coord in cache_values:
                ctype, val = cache_values[coord]
                if ctype == "str":
                    cell.attrib["t"] = "str"
                else:
                    cell.attrib.pop("t", None)
                existing_v = cell.find(f"{{{NS_MAIN}}}v")
                if existing_v is not None:
                    cell.remove(existing_v)
                v_el = ET.SubElement(cell, f"{{{NS_MAIN}}}v")
                v_el.text = val
        patched_xml = ET.tostring(root, encoding="utf-8", xml_declaration=True)

        with ZipFile(tmp_path, "w", compression=ZIP_DEFLATED) as zout:
            for item in zin.infolist():
                if item.filename == target_xml:
                    zout.writestr(item, patched_xml)
                else:
                    zout.writestr(item, zin.read(item.filename))

    shutil.move(str(tmp_path), str(xlsx_path))
    return stats
