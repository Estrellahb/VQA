"""Workbook early-stop hints must use adjacent fully graded failed rounds."""
import csv
from pathlib import Path
import tempfile
import unittest
import xml.etree.ElementTree as ET
import zipfile

from score_workbook import FIELDS, build_scores


class ScoreWorkbookTest(unittest.TestCase):
    def build(self, rounds):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source, workbook = root/'scores.csv', root/'scores.xlsx'
            with source.open('w', encoding='utf-8-sig', newline='') as stream:
                writer = csv.DictWriter(stream, fieldnames=FIELDS)
                writer.writeheader()
                for number, result in rounds:
                    for index in range(10):
                        judgement, score, reason = '正确', '1', 'Synthetic test judgement'
                        if index == 0 and result == 'failure':
                            judgement, score = '错误', '0'
                        elif index == 0 and result == 'incomplete':
                            judgement, score, reason = '未完成', '', ''
                        writer.writerow(dict(model='gemini-4-argon', round=f'round-{number:02d}',
                                             item_id=f'q{index+1:02d}', judgement=judgement,
                                             score=score, evidence='待评价', reason=reason))
            build_scores(source, workbook, 10)
            with zipfile.ZipFile(workbook) as archive:
                xml = ET.fromstring(archive.read('xl/worksheets/sheet1.xml'))
            ns = {'s': 'http://schemas.openxmlformats.org/spreadsheetml/2006/main'}
            return [cell.find('s:is/s:t', ns).text for cell in xml.findall('.//s:c', ns)
                    if cell.attrib['r'].startswith('H') and int(cell.attrib['r'][1:]) >= 7]

    def test_adjacent_complete_failures_can_stop(self):
        self.assertEqual(self.build([(1, 'failure'), (2, 'failure')]), ['继续下一轮', '可提前停止'])

    def test_incomplete_round_breaks_failure_streak(self):
        self.assertEqual(self.build([(1, 'failure'), (2, 'incomplete'), (3, 'failure')]),
                         ['继续下一轮', '补齐评分/复核', '继续下一轮'])

    def test_missing_round_breaks_failure_streak(self):
        self.assertEqual(self.build([(1, 'failure'), (3, 'failure')]), ['继续下一轮', '继续下一轮'])

    def test_success_breaks_failure_streak(self):
        self.assertEqual(self.build([(1, 'failure'), (2, 'success'), (3, 'failure')]),
                         ['继续下一轮', '继续下一轮', '继续下一轮'])

    def test_two_failures_after_gap_can_stop(self):
        self.assertEqual(self.build([(1, 'failure'), (3, 'failure'), (4, 'failure')]),
                         ['继续下一轮', '继续下一轮', '可提前停止'])

    def test_string_formula_cells_declare_str_type(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source, workbook = root/'scores.csv', root/'scores.xlsx'
            with source.open('w', encoding='utf-8-sig', newline='') as stream:
                writer = csv.DictWriter(stream, fieldnames=FIELDS)
                writer.writeheader()
                for round_num, all_ungraded in ((1, False), (2, True)):
                    for index in range(10):
                        if all_ungraded:
                            row = dict(model='gemini-4-argon', round=f'round-{round_num:02d}',
                                       item_id=f'q{index+1:02d}', judgement='待复核',
                                       score='', evidence='待评价', reason='')
                        else:
                            row = dict(model='gemini-4-argon', round=f'round-{round_num:02d}',
                                       item_id=f'q{index+1:02d}', judgement='错误' if index == 0 else '正确',
                                       score='0' if index == 0 else '1', evidence='充分', reason='Checked')
                        writer.writerow(row)
            build_scores(source, workbook, 10)
            with zipfile.ZipFile(workbook) as archive:
                xml = ET.fromstring(archive.read('xl/worksheets/sheet1.xml'))
            ns = {'s': 'http://schemas.openxmlformats.org/spreadsheetml/2006/main'}
            cells = {c.attrib['r']: c for c in xml.findall('.//s:c', ns)}
            # G7 ("否") and G8 ("待评完") return strings, so OOXML requires t="str".
            self.assertEqual(cells['G7'].attrib.get('t'), 'str')
            self.assertEqual(cells['G7'].find('s:v', ns).text, '否')
            self.assertEqual(cells['G8'].attrib.get('t'), 'str')
            self.assertEqual(cells['G8'].find('s:v', ns).text, '待评完')
            # F8 returns "" when E8=0 -> t="str"; F7 is numeric -> no string type.
            self.assertEqual(cells['F8'].attrib.get('t'), 'str')
            self.assertIsNone(cells['F7'].attrib.get('t'))


if __name__ == '__main__':
    unittest.main()
