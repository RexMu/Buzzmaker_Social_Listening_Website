"""具上限保護且僅讀取數值的 XLSX 解析器，不依賴資料庫或網頁框架。"""
import hashlib
import json
import re
import zipfile
from collections import Counter, defaultdict
from datetime import date, datetime, timedelta
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit
from openpyxl import load_workbook
from openpyxl.utils.datetime import from_excel

STANDARD_RATINGS = ('正評', '負評', '複合', '一般')
PLATFORMS = {'threads': 'Threads', 'ptt': 'PTT', 'facebook': 'Facebook', 'mobile01': 'Mobile01', 'dcard': 'Dcard'}
MIN_VALID_DATE = date(2010, 1, 1)
MAX_FUTURE_DAYS = 1
STALE_WARNING_DAYS = 730
MAX_REPORTED_DATE_ERRORS = 10
MAX_REPORTED_DATE_WARNINGS = 10
HEADERS = {
    'voice': ('開題日期', '網站', '版面', '標題', '回應總數', '正評', '負評', '複合', '一般'),
    'content': ('網站', '版面', '標題', '內文', '評價'),
    'competitor': ('開題日期', '網站', '版面', '標題', '回應總數'),
    'execution': ('網站', '版面', '標題', '帳號', '日期', '內文', '評價', '已置入'),
}
REQUIRED_SHEETS = ('voice', 'content', 'competitor')
OPTIONAL_SHEETS = ('execution',)
SHEET_LABELS = {'voice': '品牌聲量', 'content': '內文一覽', 'competitor': '競品聲量', 'execution': '平衡置入'}


def _sheet_name_hint(title):
    """依分頁名稱關鍵字推測工作表類型（支援未冠品牌名的「聲量」、「內文一覽」等命名）。"""
    normalized = text(title).replace(' ', '')
    if '競品' in normalized:
        return 'competitor'
    if '內文' in normalized:
        return 'content'
    if '平衡' in normalized or '置入' in normalized:
        return 'execution'
    if '聲量' in normalized:
        return 'voice'
    return None

class ExcelError(ValueError):
    pass

def text(value):
    return str(value).strip() if value is not None else ''

def fingerprint(value):
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':')).encode()).hexdigest()

def canonical_url(raw):
    try:
        p = urlsplit(raw)
        if p.scheme not in ('http', 'https') or not p.hostname or p.username or p.password:
            return ''
        host = p.netloc.lower().removeprefix('www.')
        host = 'threads.com' if host in ('threads.net', 'threads.com') else host
        query = [(k, v) for k, v in parse_qsl(p.query, keep_blank_values=True) if not k.lower().startswith('utm_') and k.lower() not in ('fbclid', 'gclid')]
        return urlunsplit(('https', host, p.path.rstrip('/'), urlencode(sorted(query)), ''))
    except ValueError:
        return ''

def parse_date(value, epoch):
    """解析儲存格為 ISO 日期字串（YYYY-MM-DD）；僅檢查格式，合理日期範圍由 parse_workbook 統一彙整檢核。"""
    if isinstance(value, datetime):
        return value.date().isoformat()
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        try:
            parsed = from_excel(value, epoch)
            parsed_date = parsed.date() if isinstance(parsed, datetime) else parsed
            if isinstance(parsed_date, date):
                return parsed_date.isoformat()
        except (ValueError, OverflowError, AttributeError):
            pass
    v = text(value)
    for fmt in ('%Y-%m-%d', '%Y/%m/%d', '%Y.%m.%d', '%Y-%m-%d %H:%M:%S', '%Y/%m/%d %H:%M:%S', '%Y-%m-%d %H:%M', '%Y/%m/%d %H:%M', '%Y-%m-%dT%H:%M:%S'):
        try:
            return datetime.strptime(v, fmt).date().isoformat()
        except ValueError:
            pass
    raise ExcelError('日期無效，請使用 Excel 日期或 YYYY-MM-DD。')

def integer(value):
    v = text(value).replace(',', '')
    if not v:
        return 0
    if not re.fullmatch(r'\d+(?:\.0+)?', v):
        raise ExcelError('數量必須為非負整數。')
    number = int(float(v))
    if number > 2_147_483_647:
        raise ExcelError('數量超出可接受範圍。')
    return number

def parse_workbook(file, aliases=None, max_bytes=20 * 1024 * 1024, max_rows=50000, reference_date=None):
    aliases = aliases or {}
    today = reference_date or date.today()
    max_allowed_date = today + timedelta(days=MAX_FUTURE_DAYS)
    file.seek(0, 2)
    if file.tell() > max_bytes:
        raise ExcelError(f'檔案超過 {max_bytes // (1024 * 1024)} MB。')
    file.seek(0)
    try:
        with zipfile.ZipFile(file) as archive:
            if len(archive.infolist()) > 2000 or sum(i.file_size for i in archive.infolist()) > 200 * 1024 * 1024:
                raise ExcelError('Excel 解壓後過大或包含過多項目。')
            if '[Content_Types].xml' not in archive.namelist():
                raise ExcelError('不是有效的 .xlsx 檔案。')
    except zipfile.BadZipFile as exc:
        raise ExcelError('無法讀取 Excel，請確認為未加密的 .xlsx 檔。') from exc
    file.seek(0)
    try:
        book = load_workbook(file, data_only=False, keep_links=False)
    except Exception as exc:
        raise ExcelError('Excel 結構無法讀取，請重新另存為 .xlsx。') from exc
    try:
        found, warnings, prepared, near_misses = {}, [], {}, {}
        for sheet in book:
            header_cells = [c for c in sheet[1] if text(c.value)]
            headers = {text(c.value): c.column - 1 for c in header_cells}
            hint = _sheet_name_hint(sheet.title)
            kind = None
            if set(HEADERS['voice']).issubset(headers):
                kind = 'voice'
            elif set(HEADERS['execution']).issubset(headers):
                kind = 'execution'
            elif set(HEADERS['content']).issubset(headers):
                kind = 'content'
            elif set(HEADERS['competitor']).issubset(headers):
                # 若分頁名稱明確為品牌「聲量」而非「競品」，避免誤判為競品聲量並記錄缺漏欄位供錯誤提示
                if hint == 'voice':
                    miss_cols = [h for h in HEADERS['voice'] if h not in headers]
                    near_misses['voice'] = (sheet.title, list(headers.keys()), miss_cols)
                else:
                    kind = 'competitor'
            if not kind:
                if hint and header_cells and hint not in near_misses:
                    miss_cols = [h for h in HEADERS[hint] if h not in headers]
                    near_misses[hint] = (sheet.title, list(headers.keys()), miss_cols)
                elif header_cells:
                    for candidate_kind in REQUIRED_SHEETS:
                        overlap = len(set(HEADERS[candidate_kind]) & set(headers))
                        if overlap >= 3 and candidate_kind not in near_misses:
                            miss_cols = [h for h in HEADERS[candidate_kind] if h not in headers]
                            near_misses[candidate_kind] = (sheet.title, list(headers.keys()), miss_cols)
                warnings.append(f'略過非資料工作表：{sheet.title}')
                continue
            if len(header_cells) > 80:
                raise ExcelError(f'「{sheet.title}」超過欄數上限（80 欄）。')
            if kind in found:
                raise ExcelError(f'有多張相同類型的工作表：{found[kind]}、{sheet.title}。')
            if len(headers) != len(header_cells):
                raise ExcelError(f'「{sheet.title}」有重複欄名。')
            found[kind] = sheet.title
            max_col = max(headers.values()) + 1
            rows = []
            for row in sheet.iter_rows(min_row=2, max_col=max_col):
                if not any(c.value is not None and text(c.value) != '' for c in row):
                    continue
                if any(c.data_type == 'f' for c in row):
                    raise ExcelError(f'「{sheet.title}」第 {row[0].row} 列含公式，請貼上為值後上傳。')
                rows.append(row)
                if len(rows) > max_rows:
                    raise ExcelError(f'「{sheet.title}」超過列數上限（{max_rows} 列）。')
            prepared[kind] = (headers, rows)
        missing_required = [k for k in REQUIRED_SHEETS if k not in prepared]
        if missing_required:
            details = []
            for k in missing_required:
                label = SHEET_LABELS[k]
                if k in near_misses:
                    stitle, found_cols, miss_cols = near_misses[k]
                    details.append(f'{label}（工作表「{stitle}」缺少欄位：{"、".join(miss_cols)}；目前第 1 列：{"、".join(found_cols[:12])}）')
                else:
                    details.append(f'{label}（必備欄位：{"、".join(HEADERS[k])}）')
            raise ExcelError('缺少工作表或欄名不符：' + '；'.join(details) + '。請下載範本比對欄位。')
        skipped_optional = [k for k in OPTIONAL_SHEETS if k not in prepared]
        if 'execution' in skipped_optional:
            warnings.append('本次檔案未包含「平衡置入」分頁，已自動略過（發布時將保留專案既有的平衡置入紀錄）。')

        def value(row, cols, name):
            return row[cols[name]].value if name in cols else None

        def cell_url(cell):
            """從儲存格優先抽取超連結目標，其次為純文字網址或內文夾帶的網址（僅接受合法 http/https）。"""
            candidates = []
            if cell.hyperlink and cell.hyperlink.target:
                candidates.append(text(cell.hyperlink.target))
            raw_text = text(cell.value)
            if raw_text:
                candidates.append(raw_text)
                match = re.search(r'https?://[^\s<>"\'）】」』]+', raw_text)
                if match:
                    candidates.append(match.group(0))
            for candidate in candidates:
                if canonical_url(candidate):
                    return candidate
            return ''

        def link(row, cols):
            for col_name in ('原文連結', '網址', '標題'):
                if col_name in cols:
                    found_url = cell_url(row[cols[col_name]])
                    if found_url:
                        return found_url
            return ''

        def checked(row, cols):
            title = text(value(row, cols, '標題'))
            plat = text(value(row, cols, '網站'))
            if not title or not plat:
                raise ExcelError('網站與標題不可空白。')
            if len(plat) > 100:
                raise ExcelError('網站名稱過長。')
            return {'platform': PLATFORMS.get(plat.casefold(), plat), 'board': text(value(row, cols, '版面')), 'title': title, 'url': link(row, cols)}

        by_url, by_title = defaultdict(list), defaultdict(list)
        cols, rows = prepared['content']
        for row in rows:
            try:
                item = checked(row, cols)
                item.update(body=text(value(row, cols, '內文')), original_rating=text(value(row, cols, '評價')) or '未分類')
                if len(item['original_rating']) > 100:
                    raise ExcelError('評價不可超過 100 字。')
                if item['url']:
                    by_url[canonical_url(item['url'])].append(item)
                by_title[(item['platform'], item['title'])].append(item)
            except ExcelError as exc:
                raise ExcelError(f'「{found["content"]}」第 {row[0].row} 列：{exc}') from exc

        records, unknown, duplicates = [], Counter(), Counter()
        seen_ids = set()
        date_errors, row_dates = [], []
        for kind in ('voice', 'competitor', 'execution'):
            if kind not in prepared:
                continue
            cols, rows = prepared[kind]
            brands = [h for h in cols if h not in HEADERS['competitor'] and h not in ('紀錄ID', '原文連結', '網址')] if kind == 'competitor' else []
            if kind == 'competitor' and not brands:
                raise ExcelError('競品聲量表至少需要一個品牌欄位。')
            for row in rows:
                try:
                    item = checked(row, cols)
                    item['date'] = parse_date(value(row, cols, '日期' if kind == 'execution' else '開題日期'), book.epoch)
                    parsed_row_date = date.fromisoformat(item['date'])
                    if parsed_row_date > max_allowed_date:
                        date_errors.append((found[kind], row[0].row, item['date'], '為未來日期'))
                    elif parsed_row_date < MIN_VALID_DATE:
                        date_errors.append((found[kind], row[0].row, item['date'], f'早於 {MIN_VALID_DATE.isoformat()}'))
                    else:
                        row_dates.append((found[kind], row[0].row, parsed_row_date))
                    if kind == 'voice':
                        matches = by_url.get(canonical_url(item['url']), []) if item['url'] else []
                        if not matches:
                            matches = by_title.get((item['platform'], item['title']), [])
                        if len(matches) == 1:
                            item.update(body=matches[0]['body'], original_rating=matches[0]['original_rating'])
                        elif len(matches) > 1 and len({(m['body'], m['original_rating']) for m in matches}) == 1:
                            item.update(body=matches[0]['body'], original_rating=matches[0]['original_rating'])
                            warnings.append(f'「{found[kind]}」第 {row[0].row} 列：內文表有重複列（內容一致），已套用其一。')
                        else:
                            item.update(body='', original_rating='未分類')
                            warnings.append(f'「{found[kind]}」第 {row[0].row} 列：內文無法唯一關聯，請補原文連結。')
                        item['rating'] = aliases.get(item['original_rating'], item['original_rating'])
                        if item['original_rating'] not in STANDARD_RATINGS and item['original_rating'] not in aliases:
                            unknown[item['original_rating']] += 1
                        item['sentiment_counts'] = {h: integer(value(row, cols, h)) for h in STANDARD_RATINGS}
                        item['replies'] = integer(value(row, cols, '回應總數'))
                    elif kind == 'competitor':
                        item['brands'] = {h: integer(value(row, cols, h)) for h in brands}
                        item['replies'] = integer(value(row, cols, '回應總數'))
                    else:
                        item.update(account=text(value(row, cols, '帳號')), body=text(value(row, cols, '內文')), rating=text(value(row, cols, '評價')), status=text(value(row, cols, '已置入')))
                        if len(item['rating']) > 100:
                            raise ExcelError('評價不可超過 100 字。')
                    explicit_id = text(value(row, cols, '紀錄ID'))
                    if explicit_id:
                        unique_id = (kind, explicit_id)
                        if unique_id in seen_ids:
                            raise ExcelError('紀錄ID 重複，請修正。')
                        seen_ids.add(unique_id)
                        identity = ['id', explicit_id]
                    elif kind == 'execution':
                        identity = [canonical_url(item['url']), item['platform'], item['date'], item['account'], item['body']]
                    else:
                        identity = ['url', canonical_url(item['url'])] if item['url'] else [item['date'], item['platform'], item['title']]
                    base = fingerprint([kind, identity])
                    duplicates[(kind, base)] += 1
                    ordinal = duplicates[(kind, base)]
                    key = fingerprint([base, ordinal])
                    if ordinal > 1:
                        warnings.append(f'「{found[kind]}」第 {row[0].row} 列：重複來源已保留為獨立紀錄，建議加入穩定的紀錄ID。')
                    records.append({'kind': kind, 'key': key, 'payload': item})
                except ExcelError as exc:
                    raise ExcelError(f'「{found[kind]}」第 {row[0].row} 列：{exc}') from exc
        if date_errors:
            sample = '、'.join(
                f'「{sheet_name}」第 {row_num} 列（{iso_date}，{reason}）'
                for sheet_name, row_num, iso_date, reason in date_errors[:MAX_REPORTED_DATE_ERRORS]
            )
            more = f'……等共 {len(date_errors)} 筆' if len(date_errors) > MAX_REPORTED_DATE_ERRORS else ''
            raise ExcelError(
                f'偵測到 {len(date_errors)} 筆異常日期（允許範圍：{MIN_VALID_DATE.isoformat()} 至 {max_allowed_date.isoformat()}）：'
                f'{sample}{more}。請修正 Excel 後重新上傳。'
            )
        if len(unknown) > 100:
            raise ExcelError('未識別評價類別過多，請先整理評價欄。')
        # 偵測早於今日超過 2 年，或與同檔最新日期相距超過 2 年之偏舊日期（放行進入預覽頁並展開警示）
        latest_record_date = max((d for _, _, d in row_dates), default=None)
        stale_cutoff_today = today - timedelta(days=STALE_WARNING_DAYS)
        stale_cutoff_latest = (latest_record_date - timedelta(days=STALE_WARNING_DAYS)) if latest_record_date else None
        stale_items = []
        for sheet_name, row_num, parsed_row_date in row_dates:
            reasons = []
            if parsed_row_date < stale_cutoff_today:
                reasons.append('早於今日超過 2 年')
            if stale_cutoff_latest and parsed_row_date < stale_cutoff_latest:
                reasons.append(f'距同檔最新日期（{latest_record_date.isoformat()}）超過 2 年')
            if reasons:
                stale_items.append(f'「{sheet_name}」第 {row_num} 列（{parsed_row_date.isoformat()}，{"、".join(reasons)}）')
        date_warnings = stale_items[:MAX_REPORTED_DATE_WARNINGS]
        if stale_items:
            warnings.append(f'偵測到 {len(stale_items)} 筆偏舊日期（早於今日或與同檔最新日期相距超過 2 年），請於預覽頁確認年份是否誤植。')
        review = [{'source': label, 'count': count, 'suggestions': [s for s in STANDARD_RATINGS if len(label) == len(s) == 2 and label[0] == s[0] and label[1] != s[1]]} for label, count in sorted(unknown.items())]
        return records, {
            'ratings': review,
            'warnings': warnings[:100],
            'date_warnings': date_warnings,
            'date_warning_total': len(stale_items),
            'sheets': found,
            'skipped_optional': skipped_optional,
            'counts': dict(Counter(r['kind'] for r in records)),
            'date_from': min((r['payload']['date'] for r in records), default=''),
            'date_to': max((r['payload']['date'] for r in records), default=''),
        }
    finally:
        book.close()
        file.seek(0)
