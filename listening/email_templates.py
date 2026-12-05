"""信件範本預設值、安全變數替換與測試寄信服務。"""
from django.conf import settings
from django.core import mail
from django.utils import timezone

DEFAULT_UPDATE_SUBJECT = '【BuzzMaker 輿情更新】{專案名稱} 數據已更新（截至 {結束日期}）'
DEFAULT_UPDATE_BODY = (
    '{客戶名稱} 您好：\n\n'
    '專案「{專案名稱}」的最新輿情數據已更新並發布，歡迎登入平台檢視完整分析。\n\n'
    '・更新時間：{更新時間}\n'
    '・資料涵蓋期間：{起始日期} 至 {結束日期}\n'
    '・品牌聲量：{品牌篇數} 篇｜競品聲量：{競品篇數} 篇｜平衡置入：{置入筆數} 筆\n\n'
    '前往檢視數據：{專案連結}\n\n'
    '— BuzzMaker 博創行銷 Social Listening 平台'
)

DEFAULT_RESET_SUBJECT = 'Social Listening 密碼重設'
DEFAULT_RESET_BODY = (
    '{姓名} 您好：\n\n'
    '你收到這封信，是因為有人為 Social Listening 帳號（{帳號}）申請重設密碼。\n\n'
    '請開啟下列連結設定新密碼：\n'
    '{重設連結}\n\n'
    '如果你未提出申請，可忽略這封信。\n\n'
    '— BuzzMaker 博創行銷 Social Listening 平台'
)

# 供後台範本編輯頁顯示的可用變數清單（點擊可直接插入游標位置）
UPDATE_TEMPLATE_VARIABLES = [
    ('{客戶名稱}', '收件客戶姓名或稱呼'),
    ('{專案名稱}', '本次發布的專案名稱'),
    ('{更新時間}', '數據發布日期與時間'),
    ('{起始日期}', '資料涵蓋起始日'),
    ('{結束日期}', '資料涵蓋截止日'),
    ('{品牌篇數}', '品牌討論聲量篇數'),
    ('{競品篇數}', '競品聲量篇數'),
    ('{置入筆數}', '平衡置入執行筆數'),
    ('{專案連結}', '專案總覽頁網址'),
]

RESET_TEMPLATE_VARIABLES = [
    ('{姓名}', '使用者顯示姓名'),
    ('{帳號}', '登入帳號名稱'),
    ('{重設連結}', '一次性密碼重設連結'),
]


def _safe_replace(template_text, variables):
    """安全替換變數佔位符，避免使用者輸入自訂大括號時拋出格式錯誤。"""
    result = str(template_text or '')
    for key, value in variables.items():
        result = result.replace('{' + key + '}', '' if value is None else str(value))
    return result


def _clean_subject(subject):
    """移除信件主旨中的換行字元，防止 SMTP 標頭注入。"""
    return ' '.join(str(subject or '').replace('\r', ' ').replace('\n', ' ').split())


def render_update_email(tpl_cfg, *, customer_name, project_name, published_at, date_from, date_to, voice_count, competitor_count, execution_count, project_url):
    """套用後台設定的「專案數據更新通知信」範本。"""
    variables = {
        '客戶名稱': customer_name,
        '專案名稱': project_name,
        '更新時間': published_at,
        '起始日期': date_from,
        '結束日期': date_to,
        '品牌篇數': voice_count,
        '競品篇數': competitor_count,
        '置入筆數': execution_count,
        '專案連結': project_url,
    }
    raw_subject = (tpl_cfg.update_subject or '').strip() or DEFAULT_UPDATE_SUBJECT
    raw_body = (tpl_cfg.update_body or '').strip() or DEFAULT_UPDATE_BODY
    return _clean_subject(_safe_replace(raw_subject, variables)), _safe_replace(raw_body, variables)


def render_reset_email(tpl_cfg, *, display_name, username, reset_url):
    """套用後台設定的「忘記密碼重設信」範本。"""
    variables = {
        '姓名': display_name,
        '帳號': username,
        '重設連結': reset_url,
    }
    raw_subject = (tpl_cfg.reset_subject or '').strip() or DEFAULT_RESET_SUBJECT
    raw_body = (tpl_cfg.reset_body or '').strip() or DEFAULT_RESET_BODY
    return _clean_subject(_safe_replace(raw_subject, variables)), _safe_replace(raw_body, variables)


def send_template_test_email(tpl_cfg, template_kind, recipient_email, actor):
    """使用示範資料寄送一封測試信，驗證 SMTP 連線與信件排版。"""
    from .models import AuditEvent

    if not settings.EMAIL_HOST:
        return {'status': 'unconfigured', 'error': '尚未在 .env 設定 EMAIL_HOST，無法寄出測試信。'}

    now_str = timezone.localtime(timezone.now()).strftime('%Y/%m/%d %H:%M')
    today_str = timezone.localdate().isoformat()
    sample_url = f'{settings.PUBLIC_URL}/'

    if template_kind == 'reset':
        subject, body = render_reset_email(
            tpl_cfg,
            display_name=actor.display_name,
            username=actor.username,
            reset_url=f'{settings.PUBLIC_URL}/accounts/reset/test-uid/test-token/',
        )
        kind_label = '忘記密碼重設信'
    else:
        subject, body = render_update_email(
            tpl_cfg,
            customer_name=actor.display_name,
            project_name='示範專案（測試信）',
            published_at=now_str,
            date_from=today_str,
            date_to=today_str,
            voice_count=128,
            competitor_count=64,
            execution_count=12,
            project_url=sample_url,
        )
        kind_label = '專案數據更新通知信'

    full_subject = f'【測試】{subject}'
    try:
        msg = mail.EmailMessage(
            subject=full_subject,
            body=body,
            from_email=settings.DEFAULT_FROM_EMAIL,
            to=[recipient_email],
        )
        msg.send(fail_silently=False)
        AuditEvent.objects.create(
            actor=actor,
            action='email_template_test_sent',
            details={'template': template_kind, 'to': recipient_email},
        )
        return {'status': 'sent', 'kind_label': kind_label, 'to': recipient_email}
    except (OSError, ValueError) as exc:
        AuditEvent.objects.create(
            actor=actor,
            action='email_template_test_failed',
            details={'template': template_kind, 'to': recipient_email, 'error': str(exc)[:200]},
        )
        return {'status': 'failed', 'error': str(exc)}
