"""建立展示用 Demo 專案與擬真 4 個月跨平台輿情數據。"""
import io
from datetime import datetime, timedelta
from django.core.exceptions import PermissionDenied
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import transaction
from django.utils import timezone
from openpyxl import Workbook
from .excel import HEADERS
from .models import AuditEvent, Project, ProjectAIAnalysis
from .services import publish_import, stage_import

# 擬真品牌討論範本（平台、版面、標題、內文、評價、基準回應數）
VOICE_TEMPLATES = [
    ('Threads', '居家生活', '{brand} 靜音除濕機實測兩週：睡眠模式幾乎聽不到聲音', '之前住套房開舊除濕機像戰車，換了 {brand} 後晚上幾乎無聲，水箱好抽又好倒，雖然單價稍高但質感很滿意。', '正評', 86),
    ('PTT', 'E-appliance', '[心得] {brand} 與 AeroPure 清淨機兩年濾網耗材費試算', '實算兩年濾網成本，{brand} 原廠耗材親民許多，油煙與灰塵感測反應也很快，整體 CP 值高。', '正評', 112),
    ('Dcard', '居家生活', '{brand} 客服排修等了三天，有人也遇過嗎？', '買了一個月遇到觸控面板偶爾失靈，線上報修後等了三天才接到通知，最後雖有免費換新但等待有點焦慮。', '負評', 64),
    ('Mobile01', '家電綜合', '新家入手 {brand} 除濕＋清淨雙機開箱分享', '外型跟無印風裝潢非常搭，App 遠端開機好用，唯一小遺憾是初次配對僅支援 2.4GHz Wi-Fi。', '複合', 49),
    ('Facebook', '好物推薦社團', '請問 {brand} 暖沙白限定色哪裡還有現貨？', '週末去專櫃問都缺貨了，想問社團有沒有人知道官網或電商哪邊補貨中？', '一般', 31),
    ('Threads', '租屋族必備', '台北連下五天雨救星！{brand} 一晚直接除滿半桶水', '厚帽 T 跟牛仔褲開乾衣模式四小時全乾，完全沒有霉味，北部租屋族大推！', '正評', 95),
    ('PTT', 'Lifeismoney', '[情報] {brand} 檔期組合特價加贈一年份濾網', '搭配信用卡回饋算下來省了快三千元，這波應該是今年最划算的入手點，已下單兩台。', '正評', 143),
    ('Dcard', '家電版', '{brand} 水箱滿水感應偶爾誤報怎麼處理？', '倒完水裝回去偶爾還會亮紅燈，要把浮球重壓一下才正常，擔心久了會卡住。', '負評', 41),
    ('Mobile01', '空調家電', '{brand} 節能標章實測一個月電費變化', '每天開 12 小時除濕加自動清淨，這期電費幾乎沒什麼暴增，省電表現讓人驚艷。', '正評', 58),
    ('Facebook', '裝潢討論區', '小坪數客廳放 {brand} 會不會太佔空間？', '客廳大概 6 坪，正在猶豫要買 {brand} 還是 AeroPure，想聽聽實際擺放過的心得。', '一般', 27),
    ('Threads', '家電開箱', '{brand} 的機身霧面材質真的很有質感，但滾輪稍微偏滑', '推來推去很順手，不過放在磁磚地上小孩碰到容易滑動，如果滾輪有煞車扣就完美了。', '複合', 38),
    ('PTT', 'E-appliance', '[問題] {brand} 濾網指示燈提早亮起正常嗎？', '才用四個月就亮更換提醒，是因為住大馬路旁落塵太多，還是系統固定計時？', '一般', 22),
    ('Dcard', '租屋版', '後悔太晚買 {brand}！過敏早上終於不再連打十個噴嚏', '開了三天睡醒鼻子明顯舒服超多，濾網拆開看已經吸了一層細毛與灰塵。', '正評', 77),
    ('Facebook', '媽媽好物交流', '{brand} 兒童安全鎖設計很貼心，不怕小朋友亂按', '家裡兩歲半超愛按發光按鈕，長按三秒就能鎖住面板，晚上面板燈也能全關不刺眼。', '正評', 53),
    ('Threads', '消費抱怨', '{brand} 官網配送比預計晚兩天才到貨', '下單寫 48 小時出貨結果遇到大檔期拖了四天，希望物流進度通知可以更即時。', '負評', 47),
    ('Mobile01', '生活家電', '{brand} 夜間模式與 KuroTech 噪音分貝儀實測對比', '距離一公尺實測 {brand} 約 24 分貝、KuroTech 約 29 分貝，兩台表現都很不錯，但 {brand} 體積略寬一點。', '複合', 66),
]

COMPETITOR_TOPICS = [
    ('PTT', 'E-appliance', '{brand} vs AeroPure 除濕力與噪音全面比較', (1, 1, 0, 0), 74),
    ('Dcard', '家電版', '預算一萬五清淨機選手：{brand}、KuroTech、PureAir 怎麼選', (1, 0, 1, 1), 62),
    ('Mobile01', '家電綜合', '五大日系與國產除濕清淨機年度評比整理', (1, 1, 1, 1), 98),
    ('Threads', '居家選物', 'AeroPure 跟 {brand} 外型都很美，實測濾網好買度差很多', (1, 1, 0, 0), 45),
    ('Facebook', '好物推薦社團', '家有寵物推薦 KuroTech 還是 {brand}？', (1, 0, 1, 0), 51),
    ('PTT', 'Lifeismoney', '雙 11 清淨機折扣整理：AeroPure、PureAir 與 {brand}', (1, 1, 0, 1), 88),
]

EXECUTION_TEMPLATES = [
    ('Threads', '居家生活', '{brand} 睡眠模式實測補充', '@home_daily_tw', '回覆除濕機噪音疑問，補充實際使用睡眠模式分貝實測與濾網清潔步驟。', '主體好感', '已置入'),
    ('PTT', 'E-appliance', '{brand} 售後換新經驗分享', 'momo_buyer99', '分享官網線上報修流程與三天到府換新機經驗，平衡先前售後等待討論。', '澄清平衡', '已置入'),
    ('Dcard', '居家生活', '{brand} 浮球保養小技巧', 'clean_living_08', '說明水箱浮球清潔與正確卡榫安裝方式，協助解決誤報滿水疑問。', '澄清平衡', '已置入'),
    ('Facebook', '好物推薦社團', '{brand} 暖沙白補貨資訊整理', 'buzz_select_02', '整理官網與主要電商補貨時程，引導有興趣消費者查看官方通路。', '主體好感', '已置入'),
    ('Mobile01', '生活家電', '{brand} Wi-Fi 配對步驟教學', 'smart_home_pro', '提供 2.4GHz 路由器快速配對圖文步驟，降低初次連線門檻。', '口碑強化', '已置入'),
]


def build_demo_workbook_bytes(brand='NovaHome'):
    """建立涵蓋近 4 個月、5 大平台的完整 Demo Excel 位元組內容。"""
    wb = Workbook()
    wb.remove(wb.active)
    today = timezone.localdate()

    voice_ws = wb.create_sheet(f'{brand}聲量'[:31])
    voice_ws.append(list(HEADERS['voice']) + ['原文連結', '紀錄ID'])

    content_ws = wb.create_sheet(f'{brand}內文一覽'[:31])
    content_ws.append(list(HEADERS['content']) + ['原文連結', '紀錄ID'])

    comp_ws = wb.create_sheet('競品聲量')
    comp_ws.append(list(HEADERS['competitor']) + [brand, 'AeroPure', 'KuroTech', 'PureAir', '原文連結', '紀錄ID'])

    exec_ws = wb.create_sheet('平衡置入')
    exec_ws.append(list(HEADERS['execution']) + ['原文連結', '紀錄ID'])

    # 產生 52 筆橫跨 116 天的品牌聲量與對應內文
    for idx in range(52):
        platform, board, title_tpl, body_tpl, rating, base_replies = VOICE_TEMPLATES[idx % len(VOICE_TEMPLATES)]
        days_ago = int((idx * 116) / 51)
        post_day = today - timedelta(days=days_ago)
        post_dt = datetime(post_day.year, post_day.month, post_day.day)
        wave = (idx // len(VOICE_TEMPLATES)) + 1
        suffix = '' if wave == 1 else f'（延伸討論 #{wave}）'
        title = title_tpl.format(brand=brand) + suffix
        body = body_tpl.format(brand=brand)
        replies = max(5, base_replies + ((idx * 17) % 35) - 12)
        url = f'https://example.com/demo/voice/{idx + 1}'
        rec_id = f'DEMO-V-{idx + 1:03d}'
        pos = 1 if rating == '正評' else 0
        neg = 1 if rating == '負評' else 0
        mix = 1 if rating == '複合' else 0
        neu = 1 if rating == '一般' else 0

        voice_ws.append([post_dt, platform, board, title, replies, pos, neg, mix, neu, url, rec_id])
        voice_ws[f'D{idx + 2}'].hyperlink = url
        content_ws.append([platform, board, title, body, rating, url, f'DEMO-C-{idx + 1:03d}'])
        content_ws[f'C{idx + 2}'].hyperlink = url

    # 產生 30 筆競品聲量比較紀錄
    for idx in range(30):
        platform, board, title_tpl, flags, base_replies = COMPETITOR_TOPICS[idx % len(COMPETITOR_TOPICS)]
        days_ago = int((idx * 112) / 29)
        post_day = today - timedelta(days=days_ago)
        post_dt = datetime(post_day.year, post_day.month, post_day.day)
        round_no = (idx // len(COMPETITOR_TOPICS)) + 1
        title = title_tpl.format(brand=brand) + ('' if round_no == 1 else f'（第 {round_no} 篇）')
        url = f'https://example.com/demo/comp/{idx + 1}'
        replies = max(8, base_replies + ((idx * 13) % 29) - 10)
        comp_ws.append([post_dt, platform, board, title, replies, flags[0], flags[1], flags[2], flags[3], url, f'DEMO-B-{idx + 1:03d}'])
        comp_ws[f'D{idx + 2}'].hyperlink = url

    # 產生 15 筆平衡置入執行紀錄
    for idx in range(15):
        platform, board, title_tpl, account, body, rating, status = EXECUTION_TEMPLATES[idx % len(EXECUTION_TEMPLATES)]
        days_ago = int((idx * 105) / 14)
        exec_day = today - timedelta(days=days_ago)
        exec_dt = datetime(exec_day.year, exec_day.month, exec_day.day)
        wave = (idx // len(EXECUTION_TEMPLATES)) + 1
        title = title_tpl.format(brand=brand) + ('' if wave == 1 else f' #{wave}')
        url = f'https://example.com/demo/exec/{idx + 1}'
        exec_ws.append([platform, board, title, account, exec_dt, body, rating, status, url, f'DEMO-E-{idx + 1:03d}'])
        exec_ws[f'C{idx + 2}'].hyperlink = url

    for sheet in wb:
        sheet.freeze_panes = 'A2'
        sheet.auto_filter.ref = sheet.dimensions
        for cell in sheet[1]:
            sheet.column_dimensions[cell.column_letter].width = 20

    output = io.BytesIO()
    wb.save(output)
    return output.getvalue()


def create_demo_project(actor):
    """由管理員一鍵建立包含 4 個月模擬數據的示範專案並自動發布。"""
    if not actor.is_manager:
        raise PermissionDenied('僅管理員可建立 Demo 專案。')
    base_name = 'NovaHome 智慧家電（Demo）'
    name = base_name
    counter = 2
    while Project.objects.filter(name=name).exists():
        name = f'NovaHome 智慧家電（Demo #{counter}）'
        counter += 1

    raw_bytes = build_demo_workbook_bytes(brand='NovaHome')
    uploaded = SimpleUploadedFile(f'novahome-demo-{timezone.localdate().isoformat()}.xlsx', raw_bytes)

    with transaction.atomic():
        project = Project.objects.create(
            name=name,
            client='展示示範品牌（自動生成）',
            primary_brand='NovaHome',
            description='系統自動建立的 Demo 輿情專案，包含近 4 個月跨平台模擬數據，僅管理員可見，可依需求手動授權給展示帳號。',
            active=True,
        )
    try:
        version = stage_import(project, actor, uploaded)
        publish_import(version, actor, {}, confirm_removed=False)
        today = timezone.localdate()
        week_start = today - timedelta(days=today.weekday())
        month_start = today.replace(day=1)
        q_month = ((today.month - 1) // 3) * 3 + 1
        quarter_start = today.replace(month=q_month, day=1)
        now_ts = timezone.now()
        demo_periods = [
            (
                ProjectAIAnalysis.Period.WEEK,
                week_start,
                '• 本週 NovaHome 討論熱度集中於開箱實測與梅雨季除濕需求，Threads 與 PTT 為主要互動來源，正評比例維持高檔。\n'
                '• 「靜音睡眠模式」與「濾網耗材透明定價」持續獲得自然好評，帶動多篇購前詢問串正向回應。',
                '• 本週 Dcard 出現零星客服排修進度詢問，建議持續追蹤售後回覆時效並主動回報檢修時間。\n'
                '• 建議搭配週末檔期活動加強濾網保養短影音與 FAQ 置入，降低新手操作門檻。',
            ),
            (
                ProjectAIAnalysis.Period.MONTH,
                month_start,
                '• 本月 NovaHome 總討論聲量穩健成長、累計回應熱度高，正評占比近半（PN 比表現穩健），顯示消費者對「靜音睡眠模式」與「濾網耗材高 CP 值」高度認可。\n'
                '• 聲量主力集中於 Threads 與 PTT（合佔逾六成），檔期優惠情報與開箱實測有效帶動跨平台自然擴散。\n'
                '• 競品比較中 NovaHome 提及度居首，較常與 AeroPure、KuroTech 同場比較；近期平衡置入執行順利補足保養與售後資訊。',
                '• 售後排修與物流等待提醒：Dcard 與 Threads 出現少數客服排修等待三天及檔期配送延遲的負評討論，建議持續追蹤回覆時效並於官網強化進度通知。\n'
                '• 水箱感應與初次配對痛點：零星貼文反映水箱浮球偶發誤報滿水與 2.4GHz Wi-Fi 配對門檻，建議延續教學圖文與平衡置入降低新手困擾。',
            ),
            (
                ProjectAIAnalysis.Period.QUARTER,
                quarter_start,
                '• 本季 NovaHome 累計聲量達 52 篇、橫跨 Threads、PTT、Dcard、Mobile01 與 Facebook 五大社群，整體口碑走勢穩定向上。\n'
                '• 與競品 AeroPure、KuroTech 相比，NovaHome 在「靜音體驗」「耗材成本」與「長輩操作直覺度」三項維度具明顯口碑優勢。\n'
                '• 累計 15 筆平衡置入有效承接高互動疑問串，將多起售後與規格疑慮轉化為正向品牌說明。',
                '• 跨月觀察顯示「旺季物流延遲」與「保固登錄流程」於促銷檔期前後易重複浮現，建議提前於大檔前佈局官方公告與客服人力。\n'
                '• 競品 KuroTech 近期主打高 CADR 與社群團購曝光，建議持續監測其價格促銷節奏並強化實測對比內容。',
            ),
        ]
        for p_code, p_start, p_summary, p_alerts in demo_periods:
            ProjectAIAnalysis.objects.create(
                project=project,
                period=p_code,
                draft_period=p_code,
                draft_summary=p_summary,
                draft_alerts=p_alerts,
                draft_date_from=p_start,
                draft_date_to=today,
                draft_generated_at=now_ts,
                draft_model='Demo 示範分析',
                published=True,
                published_summary=p_summary,
                published_alerts=p_alerts,
                published_date_from=p_start,
                published_date_to=today,
                published_period=p_code,
                published_at=now_ts,
                published_by=actor,
            )
        AuditEvent.objects.create(
            project=project,
            actor=actor,
            action='demo_project_created',
            details={'name': project.name, 'version': str(version.pk)},
        )
        return project, version
    except Exception:
        project.delete()
        raise
