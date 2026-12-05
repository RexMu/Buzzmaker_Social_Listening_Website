"""AI API 金鑰加密管理、多供應商呼叫、模型清單查詢與專案輿情分析草稿／發布服務。"""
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

# 各 AI 供應商官方定價頁面與預設模型設定
PROVIDER_PRICING = {
    AISettings.Provider.GEMINI: {
        'label': 'Google（Gemini）',
        'pricing_url': 'https://ai.google.dev/gemini-api/docs/pricing',
        'default_model': 'gemini-2.5-flash',
        'models': 'gemini-2.5-flash、gemini-2.5-pro',
    },
    AISettings.Provider.OPENAI: {
        'label': 'OpenAI',
        'pricing_url': 'https://openai.com/api/pricing/',
        'default_model': 'gpt-4o-mini',
        'models': 'gpt-4o-mini、gpt-4.1-mini、gpt-4.1',
    },
    AISettings.Provider.ANTHROPIC: {
        'label': 'Anthropic（Claude）',
        'pricing_url': 'https://docs.claude.com/en/docs/about-claude/pricing',
        'default_model': 'claude-sonnet-4-5',
        'models': 'claude-sonnet-4-5、claude-haiku-4-5',
    },
    AISettings.Provider.COMPATIBLE: {
        'label': 'OpenAI 相容端點',
        'pricing_url': 'https://openrouter.ai/models',
        'default_model': '',
        'models': '依自訂端點填寫（如 openai/gpt-4o-mini、google/gemini-2.5-flash）',
    },
}

# OpenAI 非文字對話模型排除關鍵字
_OPENAI_EXCLUDE = (
    'audio', 'realtime', 'transcribe', 'tts', 'image', 'embedding', 'moderation',
    'search', 'whisper', 'dall-e', 'davinci', 'babbage', 'instruct', 'codex', 'computer-use',
)
_GEMINI_EXCLUDE = ('embedding', 'imagen', 'veo', 'tts', 'aqa')
_THINKING_HINTS = ('reasoning', 'thinking', 'effort', 'budget', 'thought')


class AIError(Exception):
    """AI API 呼叫或設定錯誤。"""


class _ThinkingUnsupported(Exception):
    """所選思考程度不被該模型支援，需自動改用下一個相容設定。"""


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


def get_provider_config(cfg, provider=None):
    """取得指定供應商的獨立設定（自動向下相容舊欄位）。"""
    prov = provider or cfg.provider
    all_cfgs = cfg.provider_configs or {}
    entry = dict(all_cfgs.get(prov) or {})
    if prov == cfg.provider:
        if not entry.get('api_key_encrypted') and cfg.api_key_encrypted:
            entry['api_key_encrypted'] = cfg.api_key_encrypted
            entry['api_key_hint'] = cfg.api_key_hint
        if not entry.get('model') and cfg.model_name:
            entry['model'] = cfg.model_name
        if not entry.get('base_url') and cfg.base_url:
            entry['base_url'] = cfg.base_url
    if not entry.get('model'):
        entry['model'] = PROVIDER_PRICING.get(prov, {}).get('default_model', '')
    entry.setdefault('api_key_encrypted', '')
    entry.setdefault('api_key_hint', '')
    entry.setdefault('base_url', '')
    return entry


def get_model_price(cfg, provider, model):
    """依「供應商 + 模型」取得記憶的輸入／輸出單價（USD / 百萬 Token）。"""
    key = f'{provider}:{(model or "").strip()}'
    stored = (cfg.model_prices or {}).get(key)
    if isinstance(stored, dict) and ('in' in stored or 'out' in stored):
        return (
            Decimal(str(stored['in'])) if stored.get('in') not in (None, '') else Decimal('0'),
            Decimal(str(stored['out'])) if stored.get('out') not in (None, '') else Decimal('0'),
        )
    if provider == cfg.provider and (model or '').strip() == (cfg.model_name or '').strip():
        return Decimal(cfg.input_price_per_million or 0), Decimal(cfg.output_price_per_million or 0)
    return Decimal('0'), Decimal('0')


def build_settings_payload(cfg):
    """產生前端 API 設定頁所需的非敏感狀態資料（絕不輸出明文金鑰）。"""
    providers = []
    models_by_provider = {}
    base_urls = {}
    for key, meta in PROVIDER_PRICING.items():
        p_cfg = get_provider_config(cfg, key)
        providers.append({
            'id': key,
            'label': meta['label'],
            'pricing_url': meta['pricing_url'],
            'configured': bool(p_cfg['api_key_encrypted']),
            'hint': p_cfg['api_key_hint'],
            'default_model': meta['default_model'],
            'models_hint': meta['models'],
        })
        models_by_provider[key] = p_cfg['model']
        base_urls[key] = p_cfg['base_url']
    prices = dict(cfg.model_prices or {})
    cur_key = f'{cfg.provider}:{(cfg.model_name or "").strip()}'
    if cfg.model_name and cur_key not in prices and (cfg.input_price_per_million or cfg.output_price_per_million):
        prices[cur_key] = {
            'in': float(cfg.input_price_per_million or 0),
            'out': float(cfg.output_price_per_million or 0),
        }
    return {
        'provider': cfg.provider,
        'thinking_level': cfg.thinking_level or AISettings.ThinkingLevel.OFF,
        'providers': providers,
        'models': models_by_provider,
        'base_urls': base_urls,
        'prices': prices,
    }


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


def estimate_cost(cfg, prompt_tokens, output_tokens, provider=None, model=None):
    """依指定供應商與模型的每百萬 Token 單價估算費用（USD）。"""
    prov = provider or cfg.provider
    mod = model or get_provider_config(cfg, prov)['model']
    in_price, out_price = get_model_price(cfg, prov, mod)
    total = (Decimal(prompt_tokens) * in_price + Decimal(output_tokens) * out_price) / Decimal(1_000_000)
    return total.quantize(Decimal('0.000001'))


def _http_request(url, method='POST', payload=None, headers=None, timeout=60):
    data = json.dumps(payload, ensure_ascii=False).encode('utf-8') if payload is not None else None
    req_headers = dict(headers or {})
    if payload is not None:
        req_headers.setdefault('Content-Type', 'application/json')
    req = urllib.request.Request(url, data=data, headers=req_headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode('utf-8'))
    except urllib.error.HTTPError as exc:
        body = ''
        try:
            body = exc.read().decode('utf-8', errors='ignore')[:400]
        except Exception:
            pass
        if exc.code == 400 and any(h in body.lower() for h in _THINKING_HINTS):
            raise _ThinkingUnsupported(body[:200]) from exc
        logger.warning('AI API HTTP error %s: %s', exc.code, body)
        raise AIError(f'AI 服務回應錯誤（HTTP {exc.code}），請確認 API Key、模型名稱或額度設定。') from exc
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        logger.exception('AI API connection failed.')
        raise AIError('無法連線至 AI 服務端點，請確認網路連線與端點網址。') from exc
    except ValueError as exc:
        raise AIError('AI 服務回傳格式無法解析。') from exc


def list_provider_models(cfg, provider):
    """使用伺服器已加密儲存的對應金鑰，向供應商即時查詢可用模型清單。"""
    p_cfg = get_provider_config(cfg, provider)
    api_key = decrypt_secret(p_cfg['api_key_encrypted'])
    if not api_key:
        raise AIError('此供應商尚未儲存 API Key，請先輸入金鑰並按「儲存 API 設定」後再讀取模型清單。')

    if provider == AISettings.Provider.GEMINI:
        base = (p_cfg['base_url'] or 'https://generativelanguage.googleapis.com/v1beta').rstrip('/')
        data = _http_request(f'{base}/models?pageSize=1000', method='GET', headers={'x-goog-api-key': api_key}, timeout=30)
        models = []
        for m in data.get('models') or []:
            name = (m.get('name') or '').removeprefix('models/')
            methods = m.get('supportedGenerationMethods') or []
            if name and 'generateContent' in methods and not any(x in name.lower() for x in _GEMINI_EXCLUDE):
                models.append(name)
        return models

    if provider == AISettings.Provider.ANTHROPIC:
        base = (p_cfg['base_url'] or 'https://api.anthropic.com/v1').rstrip('/')
        data = _http_request(
            f'{base}/models?limit=100',
            method='GET',
            headers={'x-api-key': api_key, 'anthropic-version': '2023-06-01'},
            timeout=30,
        )
        return [m['id'] for m in (data.get('data') or []) if m.get('id')]

    if provider == AISettings.Provider.OPENAI:
        base = (p_cfg['base_url'] or 'https://api.openai.com/v1').rstrip('/')
        data = _http_request(f'{base}/models', method='GET', headers={'Authorization': f'Bearer {api_key}'}, timeout=30)
        items = data.get('data') or []
        ids = [
            m['id'] for m in items
            if (m.get('id') or '').startswith(('gpt-', 'o1', 'o3', 'o4', 'chatgpt-'))
            and not any(x in m['id'].lower() for x in _OPENAI_EXCLUDE)
        ]
        created = {m['id']: m.get('created', 0) for m in items if m.get('id')}
        return sorted(ids, key=lambda mid: -created.get(mid, 0))

    if provider == AISettings.Provider.COMPATIBLE:
        base = (p_cfg['base_url'] or '').rstrip('/')
        if not base:
            raise AIError('請先填寫自訂 API 端點網址並儲存，再讀取模型清單。')
        data = _http_request(f'{base}/models', method='GET', headers={'Authorization': f'Bearer {api_key}'}, timeout=30)
        return sorted({m['id'] for m in (data.get('data') or []) if m.get('id')})

    raise AIError('不支援的 AI 供應商。')


def _thinking_variants(provider, level):
    """各供應商思考程度候選設定，不支援時自動降級至下一個。"""
    lvl = level if level in AISettings.ThinkingLevel.values else AISettings.ThinkingLevel.OFF
    if provider == AISettings.Provider.GEMINI:
        return {
            'off': [{'thinkingBudget': 0}, {'thinkingLevel': 'minimal'}, {'thinkingLevel': 'low'}, None],
            'low': [{'thinkingLevel': 'low'}, {'thinkingBudget': 1024}, None],
            'medium': [{'thinkingLevel': 'medium'}, {'thinkingBudget': 4096}, None],
            'default': [None],
        }[lvl]
    if provider == AISettings.Provider.ANTHROPIC:
        return {'off': [None], 'low': [1024, None], 'medium': [4096, None], 'default': [None]}[lvl]
    if provider == AISettings.Provider.OPENAI:
        return {'off': ['none', 'minimal', 'low', None], 'low': ['low', None], 'medium': ['medium', None], 'default': [None]}[lvl]
    return [None]


def _call_once(provider, base_url, api_key, model, prompt, max_output_tokens, variant):
    system_prompt = '你是台灣資深公關與品牌輿情分析師，請一律使用繁體中文（台灣常用詞彙）回覆，絕不捏造資料中未出現的數字。'

    if provider == AISettings.Provider.GEMINI:
        base = (base_url or 'https://generativelanguage.googleapis.com/v1beta').rstrip('/')
        url = f'{base}/models/{model}:generateContent'
        gen = {'temperature': 0.3, 'maxOutputTokens': max_output_tokens}
        if variant:
            gen['thinkingConfig'] = variant
        body = {
            'systemInstruction': {'parts': [{'text': system_prompt}]},
            'contents': [{'role': 'user', 'parts': [{'text': prompt}]}],
            'generationConfig': gen,
        }
        result = _http_request(url, method='POST', payload=body, headers={'x-goog-api-key': api_key})
        candidates = result.get('candidates') or []
        parts = ((candidates[0].get('content') or {}).get('parts') or []) if candidates else []
        # 過濾模型內部思考片段，僅保留正式回覆文字
        text = ''.join(p.get('text', '') for p in parts if 'text' in p and not p.get('thought')).strip()
        if not text:
            reason = (candidates[0].get('finishReason') if candidates else None) or result.get('promptFeedback') or 'UNKNOWN'
            raise AIError(f'Gemini 未回傳文字內容（原因：{reason}），建議檢查思考程度或更換模型。')
        usage = result.get('usageMetadata') or {}
        in_tok = int(usage.get('promptTokenCount') or 0)
        out_tok = int(usage.get('candidatesTokenCount') or 0) + int(usage.get('thoughtsTokenCount') or 0)
        return text, in_tok, out_tok

    if provider == AISettings.Provider.ANTHROPIC:
        base = (base_url or 'https://api.anthropic.com/v1').rstrip('/')
        url = f'{base}/messages'
        body = {
            'model': model,
            'system': system_prompt,
            'messages': [{'role': 'user', 'content': prompt}],
            'max_tokens': (variant + max_output_tokens) if variant else max_output_tokens,
        }
        if variant:
            body['thinking'] = {'type': 'enabled', 'budget_tokens': variant}
        else:
            body['temperature'] = 0.3
        result = _http_request(
            url,
            method='POST',
            payload=body,
            headers={'x-api-key': api_key, 'anthropic-version': '2023-06-01'},
        )
        blocks = result.get('content') or []
        text = ''.join(b.get('text', '') for b in blocks if b.get('type') == 'text').strip()
        if not text:
            raise AIError(f'Claude 未回傳文字內容（原因：{result.get("stop_reason") or "UNKNOWN"}）。')
        usage = result.get('usage') or {}
        return text, int(usage.get('input_tokens') or 0), int(usage.get('output_tokens') or 0)

    # OpenAI 或 OpenAI 相容端點
    base = (base_url or 'https://api.openai.com/v1').rstrip('/')
    if provider == AISettings.Provider.COMPATIBLE and not base_url:
        raise AIError('使用 OpenAI 相容端點時，請填入自訂 API 端點網址。')
    url = f'{base}/chat/completions'
    is_reasoning = model.lower().startswith(('o1', 'o3', 'o4', 'gpt-5'))
    body = {
        'model': model,
        'messages': [
            {'role': 'system', 'content': system_prompt},
            {'role': 'user', 'content': prompt},
        ],
    }
    if is_reasoning:
        body['max_completion_tokens'] = max_output_tokens
    else:
        body['max_tokens'] = max_output_tokens
        body['temperature'] = 0.3
    if variant and provider == AISettings.Provider.OPENAI:
        body['reasoning_effort'] = variant
    result = _http_request(url, method='POST', payload=body, headers={'Authorization': f'Bearer {api_key}'})
    choices = result.get('choices') or []
    text = (((choices[0].get('message') or {}).get('content')) or '').strip() if choices else ''
    if not text:
        reason = (choices[0].get('finish_reason') if choices else None) or 'UNKNOWN'
        raise AIError(f'模型未回傳文字內容（原因：{reason}）。')
    usage = result.get('usage') or {}
    return text, int(usage.get('prompt_tokens') or 0), int(usage.get('completion_tokens') or 0)


def call_ai_model(cfg, prompt, max_output_tokens=4096):
    """依供應商與思考程度呼叫 AI 模型（不支援思考設定時自動降級重試）。"""
    p_cfg = get_provider_config(cfg, cfg.provider)
    api_key = decrypt_secret(p_cfg['api_key_encrypted'])
    if not api_key:
        raise AIError('尚未設定有效的 AI API Key，請先於「API 設定」填入並儲存。')
    model = (p_cfg['model'] or '').strip()
    if not model:
        raise AIError('尚未選擇或輸入 AI 模型名稱。')

    variants = _thinking_variants(cfg.provider, cfg.thinking_level)
    last_err = None
    for variant in variants:
        try:
            return _call_once(cfg.provider, p_cfg['base_url'], api_key, model, prompt, max_output_tokens, variant)
        except _ThinkingUnsupported as exc:
            last_err = exc
            continue
    raise AIError(f'模型不支援目前的思考程度設定：{last_err}')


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
    parts = re.split(r'\n+(?=(?:可能提醒|風險提醒|預警提醒|提醒事項))', cleaned, maxsplit=1)
    if len(parts) == 2:
        return parts[0].strip(), parts[1].strip()
    return cleaned, ''


def test_ai_connection(cfg):
    """測試目前儲存的 AI API 設定是否可正常連線（提供充足額度避免思考型模型截斷）。"""
    text, in_tok, out_tok = call_ai_model(cfg, '請只回覆「連線成功」四個字。', max_output_tokens=1024)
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

    anchor = timezone.localdate()
    date_from, date_to = period_bounds(period, anchor)
    prompt, count = build_analysis_prompt(project, version, period, date_from, date_to)
    if count == 0:
        latest = version.records.order_by('-date').values_list('date', flat=True).first()
        if latest:
            date_from, date_to = period_bounds(period, latest)
            prompt, count = build_analysis_prompt(project, version, period, date_from, date_to)
    if count == 0:
        raise ValidationError('所選區間內沒有可供分析的資料。')

    active_model = get_provider_config(cfg, cfg.provider)['model']
    try:
        raw_text, prompt_tokens, output_tokens = call_ai_model(cfg, prompt, max_output_tokens=4096)
    except AIError as exc:
        AuditEvent.objects.create(project=project, actor=actor, action='ai_analysis_failed', details={'period': period, 'error': str(exc)[:200]})
        raise ValidationError(str(exc)) from exc

    summary, alerts = parse_ai_response(raw_text)
    if not summary and not alerts:
        raise ValidationError('AI 模型未回傳有效的分析內容，請重試。')

    cost = estimate_cost(cfg, prompt_tokens, output_tokens, provider=cfg.provider, model=active_model)
    analysis, _ = ProjectAIAnalysis.objects.get_or_create(project=project, period=period)
    analysis.draft_period = period
    analysis.draft_summary = summary
    analysis.draft_alerts = alerts
    analysis.draft_date_from = date_from
    analysis.draft_date_to = date_to
    analysis.draft_generated_at = timezone.now()
    analysis.draft_model = active_model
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
            'model': active_model,
            'prompt_tokens': prompt_tokens,
            'output_tokens': output_tokens,
            'estimated_cost': str(cost),
        },
    )
    return analysis


def publish_project_ai_analysis(project, summary, alerts, period, date_from, date_to, actor):
    """管理員審閱微調後，將指定區間（本週／本月／本季）的 AI 摘要正式發布至專案前台總覽頁。"""
    if not actor.is_manager:
        raise PermissionDenied('僅管理員可發布 AI 分析。')
    target_period = period if period in ProjectAIAnalysis.Period.values else ProjectAIAnalysis.Period.MONTH
    analysis, _ = ProjectAIAnalysis.objects.get_or_create(project=project, period=target_period)
    analysis.draft_period = target_period
    analysis.draft_summary = summary.strip()
    analysis.draft_alerts = alerts.strip()
    analysis.published = True
    analysis.published_summary = summary.strip()
    analysis.published_alerts = alerts.strip()
    analysis.published_period = target_period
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


def unpublish_project_ai_analysis(project, actor, period=None):
    """暫時從專案前台隱藏指定區間（或全部）的 AI 分析分頁。"""
    if not actor.is_manager:
        raise PermissionDenied('僅管理員可調整前台顯示。')
    qs = ProjectAIAnalysis.objects.filter(project=project, published=True)
    if period in ProjectAIAnalysis.Period.values:
        qs = qs.filter(period=period)
    for analysis in qs:
        analysis.published = False
        analysis.save(update_fields=['published'])
        AuditEvent.objects.create(
            project=project,
            actor=actor,
            action='ai_analysis_unpublished',
            details={'period': analysis.period},
        )
