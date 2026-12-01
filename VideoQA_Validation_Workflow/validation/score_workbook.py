#!/usr/bin/env python3
"""Build a portable two-sheet scores.xlsx from reviewed score rows (stdlib only)."""
from __future__ import annotations

import csv
from collections import defaultdict
from pathlib import Path
import re
from xml.sax.saxutils import escape
import zipfile

FIELDS = ('model', 'round', 'item_id', 'judgement', 'score', 'evidence', 'reason')
HEADERS = ('模型', '轮次', '题号', '判定', '得分', '证据评价', '判分理由')
MODELS = ('gemini-4-argon', 'gemini-4-carbon', 'gemini-4-neon')
REQUIRED_MODELS = ('gemini-4-argon', 'gemini-4-neon')
MODEL_ID_RE = re.compile(r'^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$')
JUDGEMENTS = ('正确', '部分正确', '错误', '未作答', '待评分', '未完成', '待复核')
EVIDENCE = ('充分', '部分支持', '不支持', '未提供', '待评价')


def is_valid_model_id(value: str) -> bool:
    return isinstance(value, str) and bool(MODEL_ID_RE.fullmatch(value)) and '..' not in value


def read_csv(path: Path) -> list[dict]:
    with path.open(newline='', encoding='utf-8-sig') as handle:
        reader = csv.DictReader(handle)
        if not set(FIELDS).issubset(reader.fieldnames or ()):
            raise ValueError('score CSV missing required columns: '+', '.join(FIELDS))
        rows = [{key: (raw.get(key) or '').strip() for key in FIELDS} for raw in reader]
    keys = [(r['model'], r['round'], r['item_id']) for r in rows]
    if len(keys) != len(set(keys)):
        raise ValueError('duplicate model/round/item score key')
    for row in rows:
        if not is_valid_model_id(row['model']) or not re.fullmatch(r'round-0[1-5]', row['round']) or not row['item_id']:
            raise ValueError('invalid model, round or item ID')
        if row['judgement'] not in JUDGEMENTS or row['evidence'] not in EVIDENCE:
            raise ValueError('invalid judgement or evidence category')
        if row['judgement'] in ('正确', '部分正确', '错误', '未作答'):
            if row['score'] != ('1' if row['judgement'] == '正确' else '0') or not row['reason']:
                raise ValueError('graded row needs matching 1/0 score and reason')
        elif row['score']:
            raise ValueError('pending/incomplete/review row must have blank score')
    return rows


def cell(ref: str, value, style: int = 0, formula: str | None = None) -> str:
    attr = f' r="{ref}" s="{style}"'
    if formula is not None:
        if value is None or isinstance(value, str):
            cached = '' if value is None else value
            return f'<c{attr} t="str"><f>{escape(formula)}</f><v>{escape(cached)}</v></c>'
        return f'<c{attr}><f>{escape(formula)}</f><v>{escape(str(value))}</v></c>'
    if value is None or value == '':
        return f'<c{attr}/>'
    if isinstance(value, (int, float)):
        return f'<c{attr}><v>{value}</v></c>'
    return f'<c{attr} t="inlineStr"><is><t>{escape(str(value))}</t></is></c>'


def worksheet(rows: list[str], columns: list[int], autofilter: str) -> str:
    cols = ''.join(f'<col min="{i}" max="{i}" width="{width}" customWidth="1"/>' for i, width in enumerate(columns, 1))
    return ('<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
            '<sheetViews><sheetView workbookViewId="0"><pane ySplit="6" topLeftCell="A7" activePane="bottomLeft" state="frozen"/></sheetView></sheetViews>'
            f'<cols>{cols}</cols><sheetData>{"".join(rows)}</sheetData><autoFilter ref="{autofilter}"/></worksheet>')


def build_scores(csv_path: Path, output: Path, expected_items: int) -> dict:
    data = read_csv(csv_path)
    if not data or expected_items < 10:
        raise ValueError('score rows and expected answer items are required')
    output = Path(output)
    if output.exists():
        raise ValueError(f'output already exists: {output}')
    groups = defaultdict(list)
    for row in data:
        groups[(row['model'], row['round'])].append(row)
    for key, items in groups.items():
        if len(items) != expected_items:
            raise ValueError(f'{key}: expected {expected_items} score rows, got {len(items)}')
    detail_rows = [f'<row r="2">{cell("A2", "视频 QA 逐题结果", 2)}</row>',
                   f'<row r="3">{cell("A3", "已评分填 1/0；待评分、未完成、待复核留空。", 0)}</row>']
    detail_rows.append('<row r="6">'+''.join(cell(f'{chr(65+i)}6', name, 1) for i, name in enumerate(HEADERS))+'</row>')
    for index, row in enumerate(data, 7):
        values = [row[k] for k in FIELDS]
        values[4] = int(values[4]) if values[4] else None
        detail_rows.append(f'<row r="{index}">'+''.join(cell(f'{chr(65+i)}{index}', value) for i, value in enumerate(values))+'</row>')
    detail_last = len(data)+6
    summary_rows = [f'<row r="2">{cell("A2", "视频 QA 逐轮汇总", 2)}</row>',
                    f'<row r="3">{cell("A3", "整轮须全部作答项均得 1 分；技术未完成和待复核不能判定达标。")}</row>']
    headings = ('模型', '轮次', '应评作答项', '正确项数', '已评分项数', '逐题正确率', '整轮全对', '下一步')
    summary_rows.append('<row r="6">'+''.join(cell(f'{chr(65+i)}6', name, 1) for i, name in enumerate(headings))+'</row>')
    failures = defaultdict(int)
    previous_round = {}
    for index, (key, items) in enumerate(sorted(groups.items()), 7):
        model, round_name = key
        round_number = int(round_name[-2:])
        correct = sum(r['score'] == '1' for r in items)
        graded = sum(r['score'] in ('0', '1') for r in items)
        full = graded == expected_items and correct == expected_items
        if graded == expected_items and not full:
            failures[model] = failures[model]+1 if previous_round.get(model) == round_number-1 else 1
        else:
            failures[model] = 0
        previous_round[model] = round_number
        action = '补齐评分/复核' if graded < expected_items else '可提前停止' if failures[model] >= 2 else '继续下一轮'
        span = f"'逐题结果'!$A$7:$A${detail_last}"
        rounds = f"'逐题结果'!$B$7:$B${detail_last}"
        scores = f"'逐题结果'!$E$7:$E${detail_last}"
        formulas = {
            'D': f'COUNTIFS({span},A{index},{rounds},B{index},{scores},1)',
            'E': f'COUNTIFS({span},A{index},{rounds},B{index},{scores},"&lt;&gt;")'.replace('&lt;&gt;', '<>'),
            'F': f'IF(E{index}=0,"",D{index}/E{index})',
            'G': f'IF(E{index}&lt;&gt;C{index},"待评完",IF(D{index}=C{index},"是","否"))'.replace('&lt;&gt;', '<>')}
        values = [model, round_name, expected_items, correct, graded, correct/graded if graded else None,
                  '是' if full else '否' if graded == expected_items else '待评完', action]
        summary_rows.append(f'<row r="{index}">'+''.join(cell(f'{chr(65+i)}{index}', value, 3 if i == 5 else 0, formulas.get(chr(65+i))) for i, value in enumerate(values))+'</row>')
    summary_last = len(groups)+6
    styles = ('<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
              '<styleSheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
              '<fonts count="3"><font><sz val="11"/><name val="Aptos"/></font><font><b/><color rgb="FFFFFFFF"/><sz val="11"/><name val="Aptos"/></font><font><b/><color rgb="FF174D3E"/><sz val="16"/><name val="Aptos"/></font></fonts>'
              '<fills count="3"><fill><patternFill patternType="none"/></fill><fill><patternFill patternType="gray125"/></fill><fill><patternFill patternType="solid"><fgColor rgb="FF17654E"/></patternFill></fill></fills>'
              '<borders count="1"><border><left/><right/><top/><bottom/><diagonal/></border></borders>'
              '<cellStyleXfs count="1"><xf numFmtId="0" fontId="0" fillId="0" borderId="0"/></cellStyleXfs>'
              '<cellXfs count="4"><xf numFmtId="0" fontId="0" fillId="0" borderId="0" xfId="0"/><xf numFmtId="0" fontId="1" fillId="2" borderId="0" xfId="0"/><xf numFmtId="0" fontId="2" fillId="0" borderId="0" xfId="0"/><xf numFmtId="10" fontId="0" fillId="0" borderId="0" xfId="0" applyNumberFormat="1"/></cellXfs>'
              '</styleSheet>')
    output.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(output, 'w', zipfile.ZIP_DEFLATED) as archive:
        archive.writestr('[Content_Types].xml', '<?xml version="1.0" encoding="UTF-8"?><Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types"><Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/><Default Extension="xml" ContentType="application/xml"/><Override PartName="/xl/workbook.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/><Override PartName="/xl/worksheets/sheet1.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/><Override PartName="/xl/worksheets/sheet2.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/><Override PartName="/xl/styles.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.styles+xml"/></Types>')
        archive.writestr('_rels/.rels', '<?xml version="1.0" encoding="UTF-8"?><Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships"><Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="xl/workbook.xml"/></Relationships>')
        archive.writestr('xl/workbook.xml', '<?xml version="1.0" encoding="UTF-8"?><workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships"><sheets><sheet name="汇总" sheetId="1" r:id="rId1"/><sheet name="逐题结果" sheetId="2" r:id="rId2"/></sheets><calcPr fullCalcOnLoad="1"/></workbook>')
        archive.writestr('xl/_rels/workbook.xml.rels', '<?xml version="1.0" encoding="UTF-8"?><Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships"><Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" Target="worksheets/sheet1.xml"/><Relationship Id="rId2" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" Target="worksheets/sheet2.xml"/><Relationship Id="rId3" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/styles" Target="styles.xml"/></Relationships>')
        archive.writestr('xl/styles.xml', styles)
        archive.writestr('xl/worksheets/sheet1.xml', worksheet(summary_rows, [23, 14, 18, 15, 16, 18, 16, 22], f'A6:H{summary_last}'))
        archive.writestr('xl/worksheets/sheet2.xml', worksheet(detail_rows, [23, 14, 16, 16, 10, 16, 70], f'A6:G{detail_last}'))
    with zipfile.ZipFile(output) as archive:
        if archive.testzip() is not None:
            raise ValueError('scores.xlsx ZIP integrity failed')
    return {'rows': len(data), 'rounds': len(groups), 'output': str(output)}


if __name__ == '__main__':
    import argparse, json
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--case-dir', type=Path, help='Infer CSV, output and answer-item count from an aligned case directory')
    parser.add_argument('--csv', type=Path)
    parser.add_argument('--output', type=Path)
    parser.add_argument('--expected-items', type=int)
    args = parser.parse_args()
    if args.case_dir:
        candidates = list(args.case_dir.glob('*_VideoQA.zip'))
        if len(candidates) != 1:
            parser.error('--case-dir must contain exactly one *_VideoQA.zip')
        with zipfile.ZipFile(candidates[0]) as archive:
            card = json.loads(archive.read('questions.json'))
        folder = args.case_dir/'rollout'/card['video_id']
        args.csv = args.csv or folder/'scores_input.csv'
        args.output = args.output or folder/'scores.xlsx'
        args.expected_items = args.expected_items or (sum(len(q.get('instances',[q])) for q in card['questions'])+
                                                    sum(len(group) for group in card['dialogues']))
    if not all((args.csv, args.output, args.expected_items)):
        parser.error('provide --case-dir or all explicit score paths')
    print(json.dumps(build_scores(args.csv, args.output, args.expected_items), ensure_ascii=False))
