import io
import unittest
from listening.excel import ExcelError, parse_workbook, canonical_url
from .factories import workbook_bytes, mutate_workbook

class ExcelParsingTests(unittest.TestCase):
    def parse(self, raw=None, **kwargs):
        return parse_workbook(io.BytesIO(raw or workbook_bytes()), **kwargs)

    def test_actual_layout_join_uses_url_not_row_or_board(self):
        records, review = self.parse()
        self.assertEqual(review['counts'], {'voice': 1, 'competitor': 1, 'execution': 1})
        voice = records[0]['payload']
        self.assertEqual(voice['body'], '洗衣機使用心得')
        self.assertEqual(voice['platform'], 'Threads')
        self.assertEqual(voice['original_rating'], '負面')
        self.assertEqual(review['ratings'][0]['suggestions'], ['負評'])

    def test_generic_project_sheet_names(self):
        records, _ = self.parse(workbook_bytes(generic=True))
        self.assertEqual(len(records), 3)

    def test_confirmed_alias_keeps_original_text(self):
        records, review = self.parse(aliases={'負面': '負評'})
        self.assertEqual(records[0]['payload']['rating'], '負評')
        self.assertEqual(records[0]['payload']['original_rating'], '負面')
        self.assertEqual(review['ratings'], [])

    def test_duplicate_rows_are_preserved_and_flagged(self):
        records, review = self.parse(workbook_bytes(duplicate=True))
        self.assertEqual(review['counts']['competitor'], 2)
        self.assertEqual(len({(r['kind'], r['key']) for r in records}), len(records))
        self.assertTrue(any('重複來源' in w for w in review['warnings']))

    def test_missing_headers_rejected(self):
        raw = mutate_workbook(workbook_bytes(), lambda w: setattr(w['LG聲量']['A1'], 'value', '錯誤日期欄'))
        with self.assertRaises(ExcelError):
            self.parse(raw)

    def test_invalid_dates_report_sheet_and_row(self):
        raw = mutate_workbook(workbook_bytes(), lambda w: setattr(w['LG聲量']['A2'], 'value', '不是日期'))
        with self.assertRaisesRegex(ExcelError, 'LG聲量.*第 2 列'):
            self.parse(raw)

    def test_formula_not_executed_or_silently_counted(self):
        raw = mutate_workbook(workbook_bytes(), lambda w: setattr(w['LG聲量']['E2'], 'value', '=1+2'))
        with self.assertRaisesRegex(ExcelError, '公式'):
            self.parse(raw)

    def test_negative_counts_rejected(self):
        with self.assertRaisesRegex(ExcelError, '非負整數'):
            self.parse(workbook_bytes(replies=-2))

    def test_invalid_zip_and_size_limit(self):
        with self.assertRaises(ExcelError):
            self.parse(b'not an xlsx')
        with self.assertRaises(ExcelError):
            self.parse(max_bytes=20)

    def test_canonicalization_does_not_allow_unsafe_links(self):
        self.assertEqual(canonical_url('javascript:alert(1)'), '')
        self.assertEqual(canonical_url('file:///etc/passwd'), '')
        self.assertEqual(canonical_url('https://www.threads.net/@a/post/x/?utm_source=x'), 'https://threads.com/@a/post/x')

    def test_stable_keys_when_reply_counts_change(self):
        old, _ = self.parse(workbook_bytes(replies=1))
        new, _ = self.parse(workbook_bytes(replies=8))
        self.assertEqual(old[0]['key'], new[0]['key'])

    def test_invalid_original_link_not_exposed(self):
        raw = mutate_workbook(workbook_bytes(), lambda w: setattr(w['LG聲量']['D2'], 'hyperlink', 'javascript:alert(1)'))
        records, _ = self.parse(raw)
        self.assertEqual(records[0]['payload']['url'], '')
