import io
import unittest
from datetime import date, timedelta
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

    def test_whitespace_integer_and_extended_datetime_formats(self):
        ref = date(2026, 12, 5)
        def edit(w):
            w['LG聲量']['A2'].value = '2026/12/01 14:30:00'
            w['LG聲量']['E2'].value = '   '
            w['競品聲量']['A2'].value = '2026-12-01'
            w['平衡置入']['E2'].value = '2026-12-02 09:15'
            # 模擬超過第 80 欄的空白格式儲存格
            w['LG聲量'].cell(row=1, column=120).value = None
        records, _ = self.parse(mutate_workbook(workbook_bytes(base_date=date(2026, 12, 1)), edit), reference_date=ref)
        voice = next(r['payload'] for r in records if r['kind'] == 'voice')
        execution = next(r['payload'] for r in records if r['kind'] == 'execution')
        self.assertEqual(voice['date'], '2026-12-01')
        self.assertEqual(voice['replies'], 0)
        self.assertEqual(execution['date'], '2026-12-02')

    def test_identical_duplicate_content_rows_keep_body(self):
        def add_dup(w):
            sheet = w['LG內文一覽']
            sheet.append(['Threads', '不同版面名稱', '洗衣機推薦', '洗衣機使用心得', '負面'])
            sheet['C3'].hyperlink = 'https://www.threads.com/@author/post/post1'
        records, review = self.parse(mutate_workbook(workbook_bytes(), add_dup))
        voice = next(r['payload'] for r in records if r['kind'] == 'voice')
        self.assertEqual(voice['body'], '洗衣機使用心得')
        self.assertTrue(any('內容一致' in msg for msg in review['warnings']))

    def test_execution_identity_uses_canonical_url(self):
        raw_a = mutate_workbook(workbook_bytes(), lambda w: setattr(w['平衡置入']['C2'], 'hyperlink', 'https://www.threads.net/@a/post/1?utm_source=ig'))
        raw_b = mutate_workbook(workbook_bytes(), lambda w: setattr(w['平衡置入']['C2'], 'hyperlink', 'https://threads.com/@a/post/1'))
        key_a = next(r['key'] for r in self.parse(raw_a)[0] if r['kind'] == 'execution')
        key_b = next(r['key'] for r in self.parse(raw_b)[0] if r['kind'] == 'execution')
        self.assertEqual(key_a, key_b)

    def test_hyperlink_attached_to_display_text_in_url_column_is_extracted(self):
        """當「原文連結」欄儲存格顯示文字為文章標題並附加超連結時，應正確擷取底層超連結網址。"""
        def add_text_hyperlink(w):
            voice = w['LG聲量']
            voice['J1'] = '原文連結'
            voice['J2'] = '想請問各位有裝過LG一對二冷氣嗎'
            voice['J2'].hyperlink = 'https://www.ptt.cc/bbs/E-appliance/M.1700000001.A.001.html'
            # 移除標題欄超連結，確保網址確實來自「原文連結」欄的超連結目標
            voice['D2'].hyperlink = None

            content = w['LG內文一覽']
            content['F1'] = '原文連結'
            content['F2'] = '原文看這裡：https://www.ptt.cc/bbs/E-appliance/M.1700000001.A.001.html'
            content['C2'].hyperlink = None

        records, _ = self.parse(mutate_workbook(workbook_bytes(), add_text_hyperlink))
        voice = next(r['payload'] for r in records if r['kind'] == 'voice')
        self.assertEqual(voice['url'], 'https://www.ptt.cc/bbs/E-appliance/M.1700000001.A.001.html')
        self.assertEqual(voice['body'], '洗衣機使用心得')

    def test_optional_execution_sheet_can_be_omitted_and_generic_names_supported(self):
        """分頁名稱未冠品牌名（如「聲量」、「內文一覽」）且省略「平衡置入」分頁時，仍可正常解析並標記已略過。"""
        def edit(w):
            w['LG聲量'].title = '聲量'
            w['LG內文一覽'].title = '內文一覽'
            del w['平衡置入']

        records, review = self.parse(mutate_workbook(workbook_bytes(), edit))
        self.assertEqual(review['counts'], {'voice': 1, 'competitor': 1})
        self.assertEqual(review['skipped_optional'], ['execution'])
        self.assertTrue(any('平衡置入' in msg for msg in review['warnings']))
        self.assertEqual(len(records), 2)

    def test_missing_voice_column_reports_exact_sheet_and_column(self):
        """品牌「聲量」分頁缺少欄位時，不應被誤判為競品聲量，並應明確點出缺漏欄位名稱。"""
        def edit(w):
            w['LG聲量'].title = '聲量'
            w['聲量']['H1'].value = '其他欄位'  # 移除「複合」欄

        with self.assertRaisesRegex(ExcelError, '聲量.*缺少欄位.*複合'):
            self.parse(mutate_workbook(workbook_bytes(), edit))

    def test_date_bounds_allow_plus_one_day_and_reject_future_or_pre_2010(self):
        """允許今日 + 1 天；超過今日 + 1 天或早於 2010-01-01 皆直接阻擋並一次彙整所有異常列。"""
        ref = date(2026, 12, 5)
        # 今日 + 1 天應可順利通過
        raw_ok = mutate_workbook(
            workbook_bytes(base_date=date(2026, 12, 4)),
            lambda w: setattr(w['LG聲量']['A2'], 'value', '2026-12-06'),
        )
        records, review = self.parse(raw_ok, reference_date=ref)
        self.assertEqual(next(r['payload']['date'] for r in records if r['kind'] == 'voice'), '2026-12-06')
        self.assertEqual(review['date_warnings'], [])

        # 同時包含未來日期（2027-12-05、2026-12-07）與早於 2010-01-01（2009-12-31），應一次彙整 3 筆回報
        def inject_bad_dates(w):
            w['LG聲量']['A2'].value = '2027/12/05'
            w['競品聲量']['A2'].value = '2009-12-31'
            w['平衡置入']['E2'].value = '2026-12-07'
        raw_bad = mutate_workbook(workbook_bytes(base_date=date(2026, 12, 4)), inject_bad_dates)
        with self.assertRaises(ExcelError) as ctx:
            self.parse(raw_bad, reference_date=ref)
        msg = str(ctx.exception)
        self.assertIn('3 筆異常日期', msg)
        self.assertIn('2027-12-05', msg)
        self.assertIn('2009-12-31', msg)
        self.assertIn('2026-12-07', msg)

    def test_stale_dates_older_than_two_years_produce_preview_date_warnings(self):
        """早於今日超過 2 年或與同檔最新日期相距超過 2 年之日期應放行並產生偏舊預覽提醒。"""
        ref = date(2026, 12, 5)
        raw_stale = mutate_workbook(
            workbook_bytes(base_date=date(2026, 12, 4)),
            lambda w: setattr(w['LG聲量']['A2'], 'value', '2024-05-01'),
        )
        _, review = self.parse(raw_stale, reference_date=ref)
        self.assertEqual(review['date_warning_total'], 1)
        self.assertEqual(len(review['date_warnings']), 1)
        self.assertIn('2024-05-01', review['date_warnings'][0])
        self.assertIn('第 2 列', review['date_warnings'][0])
