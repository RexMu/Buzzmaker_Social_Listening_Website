import io
from datetime import date, datetime, timedelta
from openpyxl import Workbook

def workbook_bytes(rating='負面', replies=5, voice=True, body='洗衣機使用心得', title='洗衣機推薦', generic=False, duplicate=False, base_date=None):
    # 預設採相對今日的近期日期（前天／昨天），確保於任何時間點與 CI 環境執行皆落在合理日期範圍內
    anchor = base_date or (date.today() - timedelta(days=2))
    voice_dt = datetime(anchor.year, anchor.month, anchor.day)
    exec_dt = voice_dt + timedelta(days=1)
    w = Workbook()
    w.remove(w.active)
    s = w.create_sheet('品牌聲量' if generic else 'LG聲量')
    s.append(['開題日期', '網站', '版面', '標題', '回應總數', '正評', '負評', '複合', '一般'])
    if voice:
        s.append([voice_dt, 'threads', '作者', title, replies, 0, 1, 0, 0])
        s['D2'].hyperlink = 'https://www.threads.net/@author/post/post1'
    c = w.create_sheet('品牌內文一覽' if generic else 'LG內文一覽')
    c.append(['網站', '版面', '標題', '內文', '評價'])
    c.append(['Threads', '不同版面名稱', title, body, rating])
    c['C2'].hyperlink = 'https://www.threads.com/@author/post/post1'
    b = w.create_sheet('競品聲量')
    b.append(['開題日期', '網站', '版面', '標題', '回應總數', 'LG', '國際牌'])
    b.append([voice_dt, 'PTT', '家電', '品牌比較', 10, 4, 2])
    b['D2'].hyperlink = 'https://example.com/comparison'
    if duplicate:
        b.append([voice_dt, 'Ptt', '家電', '品牌比較', 10, 4, 2])
        b['D3'].hyperlink = 'https://example.com/comparison'
    e = w.create_sheet('平衡置入')
    e.append(['網站', '版面', '標題', '帳號', '日期', '內文', '評價', '已置入'])
    e.append(['Facebook', '家電討論', '執行紀錄', '範例帳號', exec_dt, '範例執行內容', '主體好感', '置入'])
    e['C2'].hyperlink = 'https://example.com/execution'
    out = io.BytesIO()
    w.save(out)
    return out.getvalue()

def mutate_workbook(raw, callback):
    from openpyxl import load_workbook
    w = load_workbook(io.BytesIO(raw))
    callback(w)
    out = io.BytesIO()
    w.save(out)
    return out.getvalue()
