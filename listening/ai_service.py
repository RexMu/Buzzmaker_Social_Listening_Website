"""AI API 金鑰加密管理、供應商呼叫與專案輿情分析草稿／發布服務。"""
import base64
import hashlib
import json
import logging
import re
import urllib.error
import urllib.request
from collections import Counter
from datetime import date, timedelta
from decimal import Decimal
from cryptography.fernet import Fernet, InvalidToken
from django.conf import settings
from django.core.exceptions import PermissionDenied, ValidationError
from django.utils import timezone
from .models import AISettings, AuditEvent, ProjectAIAnalysis

logger = logging.getLogger(__name__)

# 各 AI 供應商官方定價頁面與常用模型建議
PROVIDER_PRICING = {
    AISettings.Provider.GEMINI: {
        'label': 'Google Gemini',
        'pricing_url': 'https://ai.google.dev/gemini-api/docs/pricing',
        'models': 'gemini-2.5-flash、gemini-2.5-pro',
    },
    AISettings.Provider.OPENAI: {
        'label': 'OpenAI',
        'pricing_url': 'https://openai.com/api/pricing/',
        'models': 'gpt-4o-mini、gpt-4.1-mini、gpt-4.1',
    },
    AISettings.Provider.COMPATIBLE: {
        'label': 'OpenAI 相容端點',
        'pricing_url': 'https://openrouter.ai/models',
        'models': '依自訂端點填寫（如 openai/gpt-4o-mini、google/gemini-2.5-flash）',
    },
}


class AIError(Exception):
    """AI API 呼叫或設定錯誤。"""


def _fernet():
    digest = hashlib.sha256(settings.SECRET_KEY.encode('utf-8')).digest()
    return Fernet(base64.urlsafe_b64encode(digest))


def encrypt_secret(raw):
    raw = (raw or '').strip()
    if not raw:
        return ''
    return _fernet().encrypt(raw.encode('utf-8')).decode('ascii')


def decrypt_secret(token):
    if not token:
        return ''
    try:
        return _fernet().decrypt(token.encode('ascii')).decode('utf-8')
    except (InvalidToken, ValueError):
        return ''


def mask_secret(raw):
    raw = (raw or '').strip()
    if not raw:
        return ''
    if len(raw) <= 8:
        return '••••' + raw[-2:]
    return f'{raw[:4]}••••••{raw[-4:]}'


def period_bounds(period, anchor=None):
    """計算本週／本月／本季的起訖日期。"""
    end = anchor or timezone.localdate()
    if period == ProjectAIAnalysis.Period.WEEK:
        start = end - timedelta(days=end.weekday())
    elif period == ProjectAIAnalysis.Period.QUARTER:
        q_month = ((end.month - 1) // 3) * 3 + 1
        start = date(end.year, q_month, 1)
    else:
        start = date(end.year, end.month, 1)
    return start, end


def estimate_cost(cfg, prompt_tokens, output_tokens):
    """依管理員設定的每百萬 Token 單價估算費用（USD）。"""
    in_price = Decimal(cfg.input_price_per_million or 0)
    out_price = Decimal(cfg.output_price_per_million or 0)
    total = (Decimal(prompt_tokens) * in_price + Decimal(output_tokens) * out_price) / Decimal(1_000_000)
    return total.quantize(Decimal('0.000001'))


def _http_json(url, payload, headers, timeout=60):
    data = json.dumps(payload, ensure_ascii=False).encode('utf-8')
    req = urllib.request.Request(url, data=data, headers={'Content-Type': 'application/json', **headers}, method='POST')
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode('utf-8'))
    except urllib.error.HTTPError as exc:
        body = ''
        try:
            body = exc.read().decode('utf-8', errors='ignore')[:300]
        except Exception:
            pass
        logger.warning('AI API HTTP error %s: %s', exc.code, body)
        raise AIError(f'AI 服務回應錯誤（HTTP {exc.code}），請確認 API Key、模型名稱或額度設定。') from exc
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        logger.exception('AI API connection failed.')
        raise AIError('無法連線至 AI 服務端點，請確認網路連線與端點網址。') from exc
    except ValueError as exc:
        raise AIError('AI 服務回傳格式無法解析。') from exc


def call_ai_model(cfg, prompt, max_output_tokens=1200):
    """依供應商呼叫 AI 模型並回傳 (文字內容, 輸入Token數, 輸出Token數)。"""
    api_key = decrypt_secret(cfg.api_key_encrypted)
    if not api_key:
        raise AIError('尚未設定有效的 AI API Key，請先於「API 設定」填入並儲存。')
    model = (cfg.model_name or '').strip()
    if not model:
        raise AIError('尚未設定 AI 模型名稱。')

    if cfg.provider == AISettings.Provider.GEMINI:
        base = (cfg.base_url or 'https://generativelanguage.googleapis.com/v1beta').rstrip('/')
        url = f'{base}/models/{model}:generateContent'
        body = {
            'contents': [{'role': 'user', 'parts': [{'text': prompt}]}],
            'generationConfig': {'temperature': 0.3, 'maxOutputTokens': max_output_tokens},
        }
        result = _http_json(url, body, {'x-goog-api-key': api_key})
        candidates = result.get('candidates') or []
        parts = ((candidates[0].get('content') or {}).get('parts') or []) if candidates else []
        text = ''.join(p.get('text', '') for p in parts).strip()
        usage = result.get('usageMetadata') or {}
        return text, int(usage.get('promptTokenCount') or 0), int(usage.get('candidatesTokenCount') or 0)

    base = (cfg.base_url or 'https://api.openai.com/v1').rstrip('/')
    if cfg.provider == AISettings.Provider.COMPATIBLE and not cfg.base_url:
        raise AIError('使用 OpenAI 相容端點時，請填入自訂 API 端點網址。')
    url = f'{base}/chat/completions'
    body = {
        'model': model,
        'temperature': 0.3,
        'max_tokens': max_output_tokens,
        'messages': [
            {'role': 'system', 'content': '你是台灣資深公關與品牌輿情分析師，請一律使用繁體中文（台灣常用詞彙）回覆，絕不捏造資料中未出現的數字。'},
            {'role': 'user', 'content': prompt},
        ],
    }
    result = _http_json(url, body, {'Authorization': f'Bearer {api_key}'})
    choices = result.get('choices') or []
    text = (((choices[0].get('message') or {}).get('content')) or '').strip() if choices else ''
    usage = result.get('usage') or {}
    return text, int(usage.get('prompt_tokens') or 0), int(usage.get('completion_tokens') or 0)


def parse_ai_response(text):
    """解析 AI 回傳的 JSON 或純文字為 (summary, alerts)。"""
    cleaned = re.sub(r'^```(?:json)?\s*|\s*```$', '', (text or '').strip(), flags=re.IGNORECASE)
    try:
        parsed = json.loads(cleaned)
        if isinstance(parsed, dict):
            summary = str(parsed.get('summary') or '').strip()
            alerts = str(parsed.get('alerts') or '').strip()
            if summary or alerts:
                return summary, alerts
    except ValueError:
        pass
    # 備援：若模型未使用 JSON 格式，嘗試依標題拆段
    parts = re.split(r'\n+(?=(?:可能提醒|風險提醒|預警提醒|提醒事項))', cleaned, maxsplit=1)
    if len(parts) == 2:
        return parts[0].strip(), parts[1].strip()
    return cleaned, ''


def test_ai_connection(cfg):
    """測試目前儲存的 AI API 設定是否可正常連線。"""
    text, in_tok, out_tok = call_ai_model(cfg, '請只回覆「連線成功」四個字。', max_output_tokens=30)
    if not text:
        raise AIError('AI 服務未回傳任何文字內容。')
    return {'reply': text[:80], 'prompt_tokens': in_tok, 'output_tokens': out_tok}


def build_analysis_prompt(project, version, period, date_from, date_to):
    """將專案指定區間數據濃縮成精確統計與高代表性文章樣本。"""
    records = list(version.records.filter(date__gte=date_from, date__lte=date_to).order_by('-date', '-pk'))
    voice = [r.payload for r in records if r.kind == 'voice']
    competitors = [r.payload for r in records if r.kind == 'competitor']
    execution = [r.payload for r in records if r.kind == 'execution']

    rating_counts = Counter(r.get('rating', '') for r in voice)
    platform_counts = Counter(r.get('platform', '') for r in voice)
    brand_counts = Counter()
    for row in competitors:
        brand_counts.update(b for b, c in row.get('brands', {}).items() if c > 0)

    pos, neg = rating_counts['正評'], rating_counts['負評']
    pn_text = f'{round(pos / neg, 1)}' if neg else ('無負評' if pos else '無資料')

    neg_samples = sorted([r for r in voice if r.get('rating') == '負評'], key=lambda x: x.get('replies', 0), reverse=True)[:15]
    top_samples = sorted(voice, key=lambda x: x.get('replies', 0), reverse=True)[:15]
    exec_samples = execution[:8]

    def fmt_post(item):
        snippet = (item.get('body') or '').replace('\n', ' ')[:160]
        return f"- [{item.get('date')}] ({item.get('platform')}/{item.get('rating')}/回應{item.get('replies', 0)}) {item.get('title')}｜{snippet}"

    period_label = dict(ProjectAIAnalysis.Period.choices).get(period, period)
    lines = [
        f'專案名稱：{project.name}（主要品牌：{project.primary_brand}）',
        f'分析範圍：{period_label}（{date_from.isoformat()} 至 {date_to.isoformat()}）',
        f'聲量統計：品牌討論 {len(voice)} 篇、累計回應 {sum(r.get("replies", 0) for r in voice)} 則、正評 {pos} 篇、負評 {neg} 篇、複合 {rating_counts["複合"]} 篇、一般 {rating_counts["一般"]} 篇、PN 比 {pn_text}',
        f'平台分布：{", ".join(f"{k} {v}篇" for k, v in platform_counts.most_common(6)) or "無資料"}',
        f'競品提及：{", ".join(f"{k} {v}篇" for k, v in brand_counts.most_common(6)) or "無資料"}',
        f'平衡置入：共執行 {len(execution)} 筆',
        '',
        '【高互動負評樣本】',
        *([fmt_post(r) for r in neg_samples] or ['- 此期間無負評文章']),
        '',
        '【高互動熱門討論樣本】',
        *([fmt_post(r) for r in top_samples] or ['- 此期間無品牌聲量文章']),
        '',
        '【近期平衡置入摘要】',
        *([f"- [{r.get('date')}] ({r.get('platform')}/{r.get('status')}) {(r.get('body') or '')[:120]}" for r in exec_samples] or ['- 此期間無平衡置入紀錄']),
        '',
        '請嚴格輸出 JSON 物件（不要加其他說明文字），包含兩個欄位：',
        '1. "summary"：2～4 點繁體中文條列摘要，總結本期聲量表現、主力平台、正負口碑與競品動態（約 150～260 字）。',
        '2. "alerts"：2～3 點繁體中文條列提醒，指出潛在公關風險、集中負評議題或建議追蹤方向（若無明顯負評則提出正向擴大或持續觀察建議，約 120～220 字）。',
        '注意：不可捏造上述統計以外的數字。',
    ]
    return '\n'.join(lines), len(records)


def run_project_ai_analysis(project, period, actor):
    """為指定專案執行 AI 輿情分析並將結果存入草稿區（尚未顯示於前台）。"""
    if not actor.is_manager:
        raise PermissionDenied('僅管理員可執行 AI 分析。')
    cfg = AISettings.get_solo()
    if not cfg.enabled:
        raise ValidationError('全站 AI 分析功能尚未啟用，請先於「API 設定」啟用。')
    version = project.current_version
    if not version:
        raise ValidationError('此專案尚未發布任何數據版本，無法執行 AI 分析。')

    # 以專案最新資料日期與系統今日取較合理區間（若今日範圍內無資料，仍按所選本週/本月/本季忠實分析）
    anchor = timezone.localdate()
    date_from, date_to = period_bounds(period, anchor)
    prompt, count = build_analysis_prompt(project, version, period, date_from, date_to)
    if count == 0:
        # 若系統當日週期內尚無資料，改以專案最新資料日期為基準重算該週/月/季，避免 Demo 或歷史檔分析不到內容
        latest = version.records.order_by('-date').values_list('date', flat=True).first()
        if latest:
            date_from, date_to = period_bounds(period, latest)
            prompt, count = build_analysis_prompt(project, version, period, date_from, date_to)
    if count == 0:
        raise ValidationError('所選區間內沒有可供分析的資料。')

    try:
        raw_text, prompt_tokens, output_tokens = call_ai_model(cfg, prompt)
    except AIError as exc:
        AuditEvent.objects.create(project=project, actor=actor, action='ai_analysis_failed', details={'period': period, 'error': str(exc)[:200]})
        raise ValidationError(str(exc)) from exc

    summary, alerts = parse_ai_response(raw_text)
    if not summary and not alerts:
        raise ValidationError('AI 模型未回傳有效的分析內容，請重試。')

    cost = estimate_cost(cfg, prompt_tokens, output_tokens)
    analysis, _ = ProjectAIAnalysis.objects.get_or_create(project=project)
    analysis.period = period
    analysis.draft_period = period
    analysis.draft_summary = summary
    analysis.draft_alerts = alerts
    analysis.draft_date_from = date_from
    analysis.draft_date_to = date_to
    analysis.draft_generated_at = timezone.now()
    analysis.draft_model = cfg.model_name
    analysis.draft_prompt_tokens = prompt_tokens
    analysis.draft_output_tokens = output_tokens
    analysis.draft_estimated_cost = cost
    analysis.save()

    AuditEvent.objects.create(
        project=project,
        actor=actor,
        action='ai_analysis_generated',
        details={
            'period': period,
            'model': cfg.model_name,
            'prompt_tokens': prompt_tokens,
            'output_tokens': output_tokens,
            'estimated_cost': str(cost),
        },
    )
    return analysis


def publish_project_ai_analysis(project, summary, alerts, period, date_from, date_to, actor):
    """管理員審閱微調後，將 AI 摘要正式發布至專案前台總覽頁。"""
    if not actor.is_manager:
        raise PermissionDenied('僅管理員可發布 AI 分析。')
    analysis, _ = ProjectAIAnalysis.objects.get_or_create(project=project)
    analysis.period = period or analysis.draft_period or ProjectAIAnalysis.Period.MONTH
    analysis.draft_summary = summary.strip()
    analysis.draft_alerts = alerts.strip()
    analysis.published = True
    analysis.published_summary = summary.strip()
    analysis.published_alerts = alerts.strip()
    analysis.published_period = analysis.period
    analysis.published_date_from = date_from or analysis.draft_date_from
    analysis.published_date_to = date_to or analysis.draft_date_to
    analysis.published_at = timezone.now()
    analysis.published_by = actor
    analysis.save()
    AuditEvent.objects.create(
        project=project,
        actor=actor,
        action='ai_analysis_published',
        details={'period': analysis.published_period},
    )
    return analysis


def unpublish_project_ai_analysis(project, actor):
    """暫時從專案前台隱藏 AI 分析卡片。"""
    if not actor.is_manager:
        raise PermissionDenied('僅管理員可調整前台顯示。')
    analysis = getattr(project, 'ai_analysis', None)
    if analysis and analysis.published:
        analysis.published = False
        analysis.save(update_fields=['published'])
        AuditEvent.objects.create(project=project, actor=actor, action='ai_analysis_unpublished', details={})
