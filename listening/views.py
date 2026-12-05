import csv
import hashlib
import hmac
import io
import json
import logging
import re
from collections import Counter, defaultdict
from datetime import date, datetime, timedelta
from functools import wraps
from urllib.parse import urlencode, urlparse
from django.conf import settings
from django.contrib import messages
from django.contrib.auth import login, update_session_auth_hash
from django.contrib.auth.decorators import login_required
from django.contrib.auth.forms import AuthenticationForm
from django.contrib.auth.views import PasswordResetView
from django.core.exceptions import PermissionDenied, ValidationError
from django.core.paginator import Paginator
from django.db import connection, transaction
from django.db.models import Min, Max, F, Q
from django.http import FileResponse, Http404, HttpResponse, HttpResponseRedirect, JsonResponse, StreamingHttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.utils.http import url_has_allowed_host_and_scheme
from django.views.decorators.http import require_POST
from openpyxl import Workbook
from .ai_service import (
    AIError,
    PROVIDER_PRICING,
    build_settings_payload,
    encrypt_secret,
    get_provider_config,
    list_provider_models,
    mask_secret,
    period_bounds,
    publish_project_ai_analysis,
    run_project_ai_analysis,
    test_ai_connection,
    unpublish_project_ai_analysis,
)
from .backup_service import (
    create_backup,
    delete_backup,
    list_backups,
    restore_backup,
    safe_backup_path,
)
from .demo import create_demo_project
from .email_templates import (
    DEFAULT_RESET_BODY,
    DEFAULT_RESET_SUBJECT,
    DEFAULT_UPDATE_BODY,
    DEFAULT_UPDATE_SUBJECT,
    RESET_TEMPLATE_VARIABLES,
    UPDATE_TEMPLATE_VARIABLES,
    send_template_test_email,
)
from .excel import ExcelError, HEADERS, STANDARD_RATINGS
from .forms import (
    AISettingsForm,
    AccountForm,
    BackupRestoreVerifyForm,
    BackupUploadRestoreForm,
    ConfiguredPasswordResetForm,
    CustomerAccountForm,
    EmailTemplateSettingsForm,
    EmailTestForm,
    FilterForm,
    ProjectAIAnalyzeForm,
    ProjectAIPublishForm,
    ProjectForm,
    RecordOverrideForm,
    ReviewForm,
    UploadForm,
)
from .models import (
    AISettings,
    AuditEvent,
    EmailTemplateSettings,
    ImportVersion,
    LoginAttempt,
    Project,
    ProjectAIAnalysis,
    RecordOverride,
    RecordScreenshot,
    SentimentAlias,
    User,
)
from .services import (
    MAX_RECORD_SCREENSHOTS,
    publish_import,
    publish_no_new_data,
    require_writer,
    restore_version,
    save_record_override,
    send_project_update_notifications,
    stage_import,
    unlock_record_override,
)

logger = logging.getLogger(__name__)
INVALID_SHEET_CHARS = re.compile(r'[\\/*?:\[\]]')

def manager_required(view):
    @wraps(view)
    @login_required
    def wrapped(request, *args, **kwargs):
        if not request.user.is_manager:
            raise PermissionDenied
        return view(request, *args, **kwargs)
    return wrapped

def get_project(request, project_id):
    return get_object_or_404(Project.objects.visible_to(request.user).select_related('current_version'), pk=project_id)

def nav_context(request, project=None):
    return {'project': project, 'can_write': project.can_write(request.user) if project else False, 'page_group': 'projects'}

def client_ip(request):
    if settings.TRUST_CF_CONNECTING_IP:
        forwarded = request.META.get('HTTP_CF_CONNECTING_IP', '').strip()
        if forwarded:
            return forwarded
    return request.META.get('REMOTE_ADDR', '')


def login_view(request):
    if request.user.is_authenticated:
        return redirect('projects')
    form = AuthenticationForm(request, data=request.POST or None)
    if request.method == 'POST':
        key = hmac.new(settings.SECRET_KEY.encode(), (request.POST.get('username', '').casefold()[:150] + '|' + client_ip(request)).encode(), hashlib.sha256).hexdigest()
        now = timezone.now()
        with transaction.atomic():
            attempt, _ = LoginAttempt.objects.select_for_update().get_or_create(key=key, defaults={'started_at': now})
            if now - attempt.started_at > timedelta(minutes=15):
                attempt.attempts, attempt.started_at = 0, now
                attempt.save(update_fields=['attempts', 'started_at'])
            if attempt.attempts >= 5:
                form.add_error(None, '登入嘗試過多，請於 15 分鐘後再試。')
            elif form.is_valid():
                login(request, form.get_user())
                attempt.delete()
                destination = request.POST.get('next', '')
                if not url_has_allowed_host_and_scheme(destination, allowed_hosts={request.get_host()}, require_https=request.is_secure()):
                    destination = reverse('projects')
                return redirect(destination or 'projects')
            else:
                LoginAttempt.objects.filter(pk=attempt.pk).update(attempts=F('attempts') + 1)
    return render(request, 'registration/login.html', {
        'form': form,
        'next': request.GET.get('next', request.POST.get('next', '')),
        'public_url': settings.PUBLIC_URL,
    })

class ConfiguredPasswordResetView(PasswordResetView):
    form_class = ConfiguredPasswordResetForm
    template_name = 'registration/password_reset_form.html'
    email_template_name = 'registration/password_reset_email.txt'
    subject_template_name = 'registration/password_reset_subject.txt'
    def form_valid(self, form):
        if not settings.EMAIL_HOST:
            form.add_error(None, '尚未啟用寄信服務，請聯絡管理員重設密碼。')
            return self.form_invalid(form)
        parsed = urlparse(settings.PUBLIC_URL)
        opts = {
            'use_https': parsed.scheme == 'https',
            'token_generator': self.token_generator,
            'from_email': self.from_email,
            'email_template_name': self.email_template_name,
            'subject_template_name': self.subject_template_name,
            'request': self.request,
            'html_email_template_name': self.html_email_template_name,
            'extra_email_context': self.extra_email_context,
            'domain_override': parsed.netloc,
        }
        try:
            form.save(**opts)
            return HttpResponseRedirect(self.get_success_url())
        except (OSError, ValueError):
            logger.exception('Password reset email delivery failed.')
            form.add_error(None, '寄信服務暫時無法使用，請聯絡管理員。')
            return self.form_invalid(form)

def health(request):
    try:
        with connection.cursor() as cursor:
            cursor.execute('SELECT 1')
        return JsonResponse({'status': 'ok'})
    except Exception:
        logger.exception('Database health check failed.')
        return JsonResponse({'status': 'unavailable'}, status=503)

@login_required
def projects(request):
    # 專案列表僅顯示啟用中的專案（停用專案統一移至「封存專案」頁）
    items = list(Project.objects.visible_to(request.user).filter(active=True).select_related('current_version').order_by('name'))
    if request.user.role == User.Role.CUSTOMER and not request.user.is_manager and len(items) == 1:
        return redirect('project_data', project_id=items[0].pk)
    return render(request, 'listening/projects.html', {**nav_context(request), 'projects': items, 'is_archived_view': False})


@login_required
def archived_projects(request):
    """封存專案頁：僅管理員與員工可見；管理員見全部停用專案，員工僅見自己有授權的停用專案，皆為唯讀。"""
    if not (request.user.is_manager or request.user.role == User.Role.EMPLOYEE):
        raise PermissionDenied('此帳號無法檢視封存專案。')
    items = list(Project.objects.visible_to(request.user).filter(active=False).select_related('current_version').order_by('name'))
    return render(request, 'listening/projects.html', {
        **nav_context(request),
        'page_group': 'archived_projects',
        'projects': items,
        'is_archived_view': True,
    })

def _existing_companies():
    return sorted({c.strip() for c in User.objects.filter(role=User.Role.CUSTOMER).exclude(company='').values_list('company', flat=True) if c.strip()})


@manager_required
def project_edit(request, project_id=None):
    project = get_object_or_404(Project, pk=project_id) if project_id else None
    form = ProjectForm(request.POST or None, instance=project)
    if request.method == 'POST' and form.is_valid():
        with transaction.atomic():
            project = form.save()
            project.members.set(form.cleaned_data['members'])
            AuditEvent.objects.create(actor=request.user, project=project, action='project_saved', details={'name': project.name, 'active': project.active, 'member_ids': sorted(project.members.values_list('pk', flat=True))})
        messages.success(request, '專案與授權已儲存。')
        return redirect('projects' if project.active else 'archived_projects')
    member_qs = list(form.fields['members'].queryset)
    if request.method == 'POST':
        selected_ids = {int(v) for v in request.POST.getlist('members') if v.isdigit()}
    elif project:
        selected_ids = set(project.members.values_list('pk', flat=True))
    else:
        selected_ids = set()
    employee_members = [u for u in member_qs if u.role == User.Role.EMPLOYEE]
    grouped_customers = defaultdict(list)
    for u in member_qs:
        if u.role == User.Role.CUSTOMER:
            grouped_customers[u.company.strip() or '未分類公司'].append(u)
    customer_groups = sorted(grouped_customers.items(), key=lambda x: (x[0] == '未分類公司', x[0]))
    return render(request, 'listening/project_edit.html', {
        **nav_context(request),
        'form': form,
        'title': '編輯專案' if project else '新增專案',
        'eyebrow': 'PROJECT MANAGEMENT',
        'employee_members': employee_members,
        'customer_groups': customer_groups,
        'selected_ids': selected_ids,
    })


@manager_required
@require_POST
def project_create_demo(request):
    project, _ = create_demo_project(request.user)
    messages.success(request, f'已建立示範專案「{project.name}」並自動發布近 4 個月模擬數據與示範 AI 摘要。')
    return redirect('project_data', project_id=project.pk)


@manager_required
def accounts(request):
    # 內部帳號管理（管理員與員工）；客戶帳號獨立於 /manage/customers/
    users = User.objects.filter(Q(role__in=[User.Role.ADMIN, User.Role.EMPLOYEE]) | Q(is_superuser=True)).prefetch_related('projects').order_by('username')
    customer_count = User.objects.filter(role=User.Role.CUSTOMER, is_superuser=False).count()
    page = Paginator(users, 25).get_page(request.GET.get('page'))
    return render(request, 'listening/accounts.html', {'page_group': 'accounts', 'page': page, 'customer_count': customer_count})


@manager_required
def account_edit(request, user_id=None):
    account = get_object_or_404(User, pk=user_id) if user_id else None
    form = AccountForm(request.POST or None, instance=account, actor=request.user)
    if request.method == 'POST' and form.is_valid():
        with transaction.atomic():
            account = form.save(commit=False)
            if form.cleaned_data['password']:
                account.set_password(form.cleaned_data['password'])
            account.save()
            account.projects.set(form.cleaned_data['projects'])
            AuditEvent.objects.create(actor=request.user, action='account_saved', details={'user_id': account.pk, 'username': account.username, 'company': account.company, 'role': account.role, 'active': account.is_active, 'project_ids': sorted(account.projects.values_list('pk', flat=True)), 'password_changed': bool(form.cleaned_data['password'])})
        if account.pk == request.user.pk and form.cleaned_data['password']:
            update_session_auth_hash(request, account)
        messages.success(request, '帳號與專案授權已儲存。')
        return redirect('customers' if account.role == User.Role.CUSTOMER and not account.is_superuser else 'accounts')
    return render(request, 'listening/edit.html', {'page_group': 'accounts', 'form': form, 'title': '編輯帳號與授權' if account else '新增內部帳號', 'eyebrow': 'ACCESS MANAGEMENT', 'company_options': _existing_companies()})


@manager_required
def customers(request):
    """客戶帳號獨立管理頁：第一層選擇公司，第二層檢視與管理該公司下的客戶帳號。"""
    customer_users = list(
        User.objects.filter(role=User.Role.CUSTOMER, is_superuser=False)
        .prefetch_related('projects')
        .order_by('company', 'username')
    )
    grouped = defaultdict(list)
    for u in customer_users:
        label = u.company.strip() or '未分類公司'
        grouped[label].append(u)
    companies = []
    for name in sorted(grouped.keys(), key=lambda x: (x == '未分類公司', x)):
        members = grouped[name]
        companies.append({
            'name': name,
            'count': len(members),
            'active_count': sum(1 for m in members if m.is_active),
            'members': members,
        })
    selected_company = request.GET.get('company', '').strip()
    valid_names = {c['name'] for c in companies}
    if selected_company not in valid_names:
        selected_company = companies[0]['name'] if companies else ''
    selected_members = grouped.get(selected_company, [])
    internal_count = User.objects.filter(Q(role__in=[User.Role.ADMIN, User.Role.EMPLOYEE]) | Q(is_superuser=True)).count()
    return render(request, 'listening/customers.html', {
        'page_group': 'customers',
        'companies': companies,
        'selected_company': selected_company,
        'selected_members': selected_members,
        'total_customers': len(customer_users),
        'internal_count': internal_count,
    })


@manager_required
def customer_edit(request, user_id=None):
    """專屬新增／編輯客戶帳號頁，鎖定為客戶角色並可快速選擇既有公司。"""
    account = get_object_or_404(User, pk=user_id, role=User.Role.CUSTOMER, is_superuser=False) if user_id else None
    initial_company = request.GET.get('company', '').strip()
    if initial_company == '未分類公司':
        initial_company = ''
    form = CustomerAccountForm(request.POST or None, instance=account, initial_company=initial_company)
    if request.method == 'POST' and form.is_valid():
        with transaction.atomic():
            account = form.save(commit=False)
            account.role = User.Role.CUSTOMER
            if form.cleaned_data['password']:
                account.set_password(form.cleaned_data['password'])
            account.save()
            account.projects.set(form.cleaned_data['projects'])
            AuditEvent.objects.create(actor=request.user, action='account_saved', details={'user_id': account.pk, 'username': account.username, 'company': account.company, 'role': account.role, 'active': account.is_active, 'project_ids': sorted(account.projects.values_list('pk', flat=True)), 'password_changed': bool(form.cleaned_data['password'])})
        messages.success(request, '客戶帳號與授權已儲存。')
        company_param = account.company.strip() or '未分類公司'
        return redirect(f"{reverse('customers')}?{urlencode({'company': company_param})}")
    return render(request, 'listening/edit.html', {
        'page_group': 'customers',
        'form': form,
        'title': '編輯客戶帳號' if account else '新增客戶帳號',
        'eyebrow': 'CLIENT ACCOUNTS',
        'company_options': _existing_companies(),
    })

def selected_version(request, project):
    if request.GET.get('version'):
        try:
            return get_object_or_404(project.versions.filter(status=ImportVersion.Status.PUBLISHED), pk=request.GET['version'])
        except (ValueError, ValidationError):
            raise Http404
    version = project.current_version
    if version and (version.project_id != project.pk or version.status != ImportVersion.Status.PUBLISHED):
        raise Http404
    return version

def filtered_records(request, version, section='overview'):
    base_records = version.records.all() if version else None
    bounds = base_records.aggregate(first=Min('date'), last=Max('date')) if base_records is not None else {'first': None, 'last': None}
    end = bounds['last'] or timezone.localdate()
    # 若最新版本涵蓋日期已推進至今日（例如「本日無新增資料」確認），讓預設篩選與趨勢圖延伸至該日期
    review_date_to = (version.review or {}).get('date_to') if version else ''
    if review_date_to:
        try:
            parsed_review_end = date.fromisoformat(review_date_to)
            if bounds['last'] is None or parsed_review_end > end:
                end = parsed_review_end
        except ValueError:
            pass
    first = bounds['first']
    if first and first.year < end.year and (end - first).days <= 366:
        default_start = first
    else:
        default_start = date(end.year, 1, 1)
    defaults = {'start': default_start.isoformat(), 'end': end.isoformat(), 'period': 'month'}
    values = {**defaults, **request.GET.dict()}
    section_kinds = {
        'overview': ('voice', 'competitor', 'execution'),
        'articles': ('voice',),
        'competition': ('voice', 'competitor'),
        'execution': ('execution',),
        'export': ('voice', 'competitor', 'execution'),
    }
    kinds = section_kinds.get(section, ('voice', 'competitor', 'execution'))
    scoped = base_records.filter(kind__in=kinds) if base_records is not None else None
    rating_kind = 'execution' if section == 'execution' else ('voice' if section != 'export' else None)
    platforms = sorted(set(scoped.values_list('platform', flat=True))) if scoped is not None else []
    if scoped is not None:
        rating_qs = scoped.filter(kind=rating_kind) if rating_kind else scoped
        ratings = sorted(r for r in set(rating_qs.values_list('rating', flat=True)) if r)
    else:
        ratings = []
    form = FilterForm(values, platforms=platforms, ratings=ratings)
    result = []
    if form.is_valid() and scoped is not None:
        filters = form.cleaned_data
        records = scoped.filter(date__gte=filters['start'], date__lte=filters['end'])
        if filters['platform']:
            records = records.filter(platform=filters['platform'])
        if filters['rating']:
            if section in ('overview', 'competition'):
                records = records.filter(Q(kind='voice', rating=filters['rating']) | ~Q(kind='voice'))
            else:
                records = records.filter(rating=filters['rating'])
        search_term = filters['search'].casefold()
        for record in records.order_by('-date', '-pk'):
            payload = record.payload
            if search_term:
                haystack_parts = [str(payload.get(k, '')) for k in ('title', 'body', 'account', 'board')]
                if record.kind == 'competitor':
                    haystack_parts.extend(str(b) for b, c in payload.get('brands', {}).items() if c > 0)
                if search_term not in ' '.join(haystack_parts).casefold():
                    continue
            result.append({'id': record.pk, 'kind': record.kind, **payload})
    return form, result

def trend(records, start, end, period):
    def bucket(day):
        if period == 'month':
            return day.replace(day=1)
        if period == 'week':
            return day - timedelta(days=day.weekday())
        return day
    counts = Counter(bucket(date.fromisoformat(r['date'])) for r in records)
    output, current = [], bucket(start)
    while current <= end and len(output) < 3662:
        output.append({'date': current.isoformat(), 'label': current.strftime('%Y/%m') if period == 'month' else current.strftime('%m/%d'), 'value': counts[current]})
        if period == 'month':
            current = date(current.year + (current.month == 12), current.month % 12 + 1, 1)
        elif period == 'week':
            current += timedelta(days=7)
        else:
            current += timedelta(days=1)
    return output

@login_required
def project_data(request, project_id, section='overview'):
    project = get_project(request, project_id)
    if section not in ('overview', 'articles', 'competition', 'execution'):
        raise Http404
    version = selected_version(request, project)
    form, rows = filtered_records(request, version, section=section)
    voice = [r for r in rows if r['kind'] == 'voice']
    execution = [r for r in rows if r['kind'] == 'execution']
    competitors = [r for r in rows if r['kind'] == 'competitor']
    platform_counts = Counter(r['platform'] for r in voice)
    rating_counts = Counter(r['rating'] for r in voice)
    brand_counts = Counter()
    for row in competitors:
        brand_counts.update(brand for brand, count in row['brands'].items() if count > 0)
    chart = trend(voice, form.cleaned_data['start'], form.cleaned_data['end'], form.cleaned_data['period']) if form.is_valid() else []
    display_rows = execution if section == 'execution' else voice
    if section == 'overview':
        display_rows = display_rows[:5]
    page = Paginator(display_rows, 20).get_page(request.GET.get('page'))
    titles = {'overview': '聲量總覽', 'articles': '文章明細', 'competition': '競品分析', 'execution': '平衡置入'}
    query = request.GET.copy()
    query.pop('page', None)
    voice_total = len(voice)
    replies_total = sum(r['replies'] for r in voice)
    pos_count = rating_counts['正評']
    neg_count = rating_counts['負評']
    # PN 比計算至小數第一位（整數自動省略 .0）
    if neg_count > 0:
        pn_raw = round(pos_count / neg_count, 1)
        pn_ratio = str(int(pn_raw)) if pn_raw == int(pn_raw) else f'{pn_raw:.1f}'
    elif pos_count > 0:
        pn_ratio = '∞'
    else:
        pn_ratio = '—'
    stats = {
        'voice': voice_total,
        'replies': replies_total,
        'avg_replies': round(replies_total / voice_total, 1) if voice_total else 0,
        'positive': pos_count,
        'negative': neg_count,
        'pos_rate': round(pos_count * 100 / voice_total) if voice_total else 0,
        'neg_rate': round(neg_count * 100 / voice_total) if voice_total else 0,
        'pn_ratio': pn_ratio,
        'execution': len(execution),
    }
    neg_query = query.copy()
    neg_query['rating'] = '負評'
    exec_query = query.copy()
    exec_query.pop('rating', None)
    negative_articles_url = f"{reverse('project_section', args=[project.pk, 'articles'])}?{neg_query.urlencode()}"
    exec_qs = exec_query.urlencode()
    execution_list_url = reverse('project_section', args=[project.pk, 'execution']) + (f'?{exec_qs}' if exec_qs else '')
    ai_analyses = []
    if section == 'overview':
        published_map = {
            a.period: a
            for a in ProjectAIAnalysis.objects.filter(project=project, published=True)
            if (a.published_summary or '').strip() or (a.published_alerts or '').strip()
        }
        ai_analyses = [
            published_map[p]
            for p in (ProjectAIAnalysis.Period.WEEK, ProjectAIAnalysis.Period.MONTH, ProjectAIAnalysis.Period.QUARTER)
            if p in published_map
        ]
    ai_analysis = ai_analyses[0] if ai_analyses else None
    platform_total = sum(platform_counts.values()) or 1
    platforms_ranked = [(label, count, round(count * 100 / platform_total)) for label, count in platform_counts.most_common()]
    rating_total = sum(rating_counts.values()) or 1
    ratings_ranked = [(label, count, round(count * 100 / rating_total)) for label, count in rating_counts.most_common()]
    brands_ranked = [(label, count, None) for label, count in brand_counts.most_common()]
    context = {
        **nav_context(request, project),
        'section': section,
        'section_title': titles[section],
        'version': version,
        'version_arg': urlencode({'version': version.pk}) if version and version.pk != project.current_version_id else '',
        'filter': form,
        'page': page,
        'query': query.urlencode(),
        'chart': chart,
        'stats': stats,
        'negative_articles_url': negative_articles_url,
        'execution_list_url': execution_list_url,
        'ai_analysis': ai_analysis,
        'ai_analyses': ai_analyses,
        'platforms': platform_counts.most_common(),
        'platforms_ranked': platforms_ranked,
        'ratings': rating_counts.most_common(),
        'ratings_ranked': ratings_ranked,
        'brands': brand_counts.most_common(),
        'brands_ranked': brands_ranked,
    }
    return render(request, 'listening/dashboard.html', context, status=200 if form.is_valid() else 400)

def _record_detail_context(request, project, version, record, edit_form=None, edit_open=False):
    version_arg = urlencode({'version': version.pk}) if version.pk != project.current_version_id else ''
    override = (
        RecordOverride.objects.filter(project=project, kind=record.kind, record_key=record.record_key)
        .select_related('updated_by')
        .prefetch_related('screenshots')
        .first()
    )
    screenshots = list(override.screenshots.all()) if override else []
    locked_labels = []
    if override:
        if override.url_locked:
            locked_labels.append('原文連結')
        if override.rating_locked:
            locked_labels.append('評價')
        if override.body_locked:
            locked_labels.append('內文')
    is_locked = bool(locked_labels)
    can_edit_record = (not version_arg) and project.can_write(request.user)
    if can_edit_record and edit_form is None:
        alias_targets = list(SentimentAlias.objects.filter(project=project).values_list('target', flat=True))
        current_rating = record.payload.get('rating', '')
        rating_choices = list(STANDARD_RATINGS) + alias_targets + ([current_rating] if current_rating and current_rating != '未分類' else [])
        edit_form = RecordOverrideForm(
            record=record,
            rating_choices=rating_choices,
            initial={
                'url': record.payload.get('url', ''),
                'rating': '' if current_rating == '未分類' else current_rating,
                'body': record.payload.get('body', ''),
            },
        )
    return {
        **nav_context(request, project),
        'record': record,
        'data': record.payload,
        'version': version,
        'version_arg': version_arg,
        'override': override,
        'screenshots': screenshots,
        'is_locked': is_locked,
        'locked_labels': locked_labels,
        'can_edit_record': can_edit_record,
        'edit_form': edit_form,
        'edit_open': edit_open,
        'max_screenshots': MAX_RECORD_SCREENSHOTS,
        'remaining_screenshot_slots': max(0, MAX_RECORD_SCREENSHOTS - len(screenshots)),
    }


@login_required
def record_detail(request, project_id, record_id):
    project = get_project(request, project_id)
    version = selected_version(request, project)
    if not version:
        raise Http404
    record = get_object_or_404(version.records, pk=record_id, project=project)
    return render(request, 'listening/record.html', _record_detail_context(request, project, version, record))


@login_required
@require_POST
def record_edit(request, project_id, record_id):
    """單篇對話細節頁手動編輯連結／評價／內文與上傳截圖，並鎖定已編輯欄位。"""
    project = get_project(request, project_id)
    require_writer(project, request.user)
    version = project.current_version
    if not version:
        raise Http404
    record = get_object_or_404(version.records, pk=record_id, project=project)
    alias_targets = list(SentimentAlias.objects.filter(project=project).values_list('target', flat=True))
    current_rating = record.payload.get('rating', '')
    rating_choices = list(STANDARD_RATINGS) + alias_targets + ([current_rating] if current_rating and current_rating != '未分類' else [])
    form = RecordOverrideForm(request.POST, record=record, rating_choices=rating_choices)
    if form.is_valid():
        try:
            new_rev, _ = save_record_override(
                project,
                record,
                request.user,
                url=form.cleaned_data.get('url'),
                rating=(form.cleaned_data.get('rating') or '未分類') if 'rating' in form.fields else None,
                body=form.cleaned_data.get('body') if 'body' in form.fields else None,
                new_screenshots=request.FILES.getlist('screenshots'),
                delete_screenshot_ids=request.POST.getlist('delete_screenshots'),
            )
            messages.success(request, '已儲存本篇修訂與截圖，已手動編輯的欄位將鎖定不被後續上傳覆蓋。')
            return redirect('record_detail', project_id=project.pk, record_id=new_rev.pk)
        except ValidationError as exc:
            form.add_error(None, exc)
    return render(
        request,
        'listening/record.html',
        _record_detail_context(request, project, version, record, edit_form=form, edit_open=True),
        status=400,
    )


@login_required
@require_POST
def record_unlock(request, project_id, record_id):
    """解除單篇欄位鎖定，恢復為日後上傳 Excel 時可重新更新。"""
    project = get_project(request, project_id)
    require_writer(project, request.user)
    version = project.current_version
    if not version:
        raise Http404
    record = get_object_or_404(version.records, pk=record_id, project=project)
    if unlock_record_override(project, record, request.user):
        messages.success(request, '已解除本篇欄位鎖定，日後上傳新 Excel 時將可重新更新連結、評價與內文。')
    else:
        messages.info(request, '本篇目前並未鎖定任何欄位。')
    return redirect('record_detail', project_id=project.pk, record_id=record.pk)


@login_required
def record_screenshot(request, project_id, screenshot_id):
    """經專案權限驗證後輸出私有截圖（符合嚴格 CSP 與私有存取原則）。"""
    project = get_project(request, project_id)
    shot = get_object_or_404(RecordScreenshot.objects.select_related('override'), pk=screenshot_id, override__project=project)
    try:
        response = FileResponse(shot.image.open('rb'), content_type=shot.content_type or 'image/png')
        response['Content-Disposition'] = f'inline; filename="{shot.pk}.{shot.extension or "png"}"'
        return response
    except (FileNotFoundError, OSError):
        raise Http404('截圖檔案已不存在，請聯絡管理員。')


@login_required
def upload(request, project_id):
    project = get_project(request, project_id)
    require_writer(project, request.user)
    form = UploadForm(request.POST or None, request.FILES or None)
    if request.method == 'POST' and form.is_valid():
        try:
            version = stage_import(project, request.user, form.cleaned_data['file'])
            return redirect('import_review', project_id=project.pk, version_id=version.pk)
        except (ExcelError, ValidationError) as exc:
            form.add_error('file', exc.messages if isinstance(exc, ValidationError) else str(exc))
    today_iso = timezone.localdate().isoformat()
    curr = project.current_version
    curr_review = (curr.review or {}) if curr else {}
    already_checked_today = bool(curr and curr_review.get('no_new_data') and curr_review.get('checked_date') == today_iso)
    return render(request, 'listening/upload.html', {
        **nav_context(request, project),
        'form': form,
        'section': 'upload',
        'today_iso': today_iso,
        'has_smtp': bool(settings.EMAIL_HOST),
        'already_checked_today': already_checked_today,
        'last_checked_at': curr.published_at if already_checked_today else None,
    })


@login_required
@require_POST
def upload_no_new_data(request, project_id):
    """確認本日無新增資料並直接發布更新（推進專案更新日期至今日）。"""
    project = get_project(request, project_id)
    require_writer(project, request.user)
    published = publish_no_new_data(project, request.user)
    today_iso = (published.review or {}).get('checked_date') or timezone.localdate().isoformat()
    messages.success(request, f'已完成本日（{today_iso}）無新增資料確認並更新專案日期。')
    if request.POST.get('notify_customers'):
        notify_result = send_project_update_notifications(project, published, request.user)
        if notify_result['status'] == 'sent':
            messages.success(request, f"已寄出更新通知信給 {notify_result['sent']} 位專案客戶。")
        elif notify_result['status'] == 'unconfigured':
            messages.warning(request, '尚未設定 SMTP 寄信服務，本次未實際寄出客戶通知信。')
        elif notify_result['status'] == 'failed':
            messages.warning(request, '已更新專案日期，但客戶通知信寄送失敗，請檢視系統紀錄與 SMTP 設定。')
        elif notify_result['status'] == 'no_recipients':
            messages.info(request, '此專案目前尚無啟用中且具 Email 的客戶帳號，未寄出通知信。')
    return redirect('project_data', project_id=project.pk)

@login_required
def import_review(request, project_id, version_id):
    project = get_project(request, project_id)
    require_writer(project, request.user)
    version = get_object_or_404(project.versions, pk=version_id)
    if version.status != ImportVersion.Status.DRAFT:
        return redirect('history', project_id=project.pk)
    form = ReviewForm(version, request.POST or None)
    if request.method == 'POST' and form.is_valid():
        try:
            has_removed = bool(version.summary.get('removed'))
            keep_existing = bool(form.cleaned_data.get('keep_existing')) if has_removed else False
            published = publish_import(
                version,
                request.user,
                form.mappings(),
                confirm_removed=has_removed and not keep_existing,
                keep_existing=keep_existing,
            )
            msg = '新版本已發布，客戶現在可以查看更新後的資料。'
            if keep_existing and published.summary.get('preserved'):
                msg += f"（已自動保留 {published.summary['preserved']} 筆舊紀錄並合併本次上傳資料）"
            messages.success(request, msg)
            if form.cleaned_data.get('notify_customers'):
                notify_result = send_project_update_notifications(project, published, request.user)
                if notify_result['status'] == 'sent':
                    messages.success(request, f"已寄出更新通知信給 {notify_result['sent']} 位專案客戶。")
                elif notify_result['status'] == 'unconfigured':
                    messages.warning(request, '尚未設定 SMTP 寄信服務，本次未實際寄出客戶通知信。')
                elif notify_result['status'] == 'failed':
                    messages.warning(request, '數據已成功發布，但客戶通知信寄送失敗，請檢視系統紀錄與 SMTP 設定。')
                elif notify_result['status'] == 'no_recipients':
                    messages.info(request, '此專案目前尚無啟用中且具 Email 的客戶帳號，未寄出通知信。')
            return redirect('project_data', project_id=project.pk)
        except ValidationError as exc:
            form.add_error(None, exc)
    return render(request, 'listening/review.html', {**nav_context(request, project), 'version': version, 'form': form, 'section': 'upload'})

@login_required
def history(request, project_id):
    project = get_project(request, project_id)
    versions = project.versions.select_related('created_by')
    if not project.can_write(request.user):
        versions = versions.filter(status=ImportVersion.Status.PUBLISHED)
    return render(request, 'listening/history.html', {**nav_context(request, project), 'section': 'history', 'page': Paginator(versions, 20).get_page(request.GET.get('page'))})

@login_required
@require_POST
def restore(request, project_id, version_id):
    project = get_project(request, project_id)
    require_writer(project, request.user)
    version = get_object_or_404(project.versions, pk=version_id)
    try:
        restore_version(version, request.user)
        messages.success(request, f'已還原至版本 {version.short_id}。')
    except ValidationError as exc:
        messages.error(request, '；'.join(exc.messages))
    return redirect('history', project_id=project.pk)

@login_required
def download_original(request, project_id, version_id):
    project = get_project(request, project_id)
    versions = project.versions.all()
    if not project.can_write(request.user):
        versions = versions.filter(status=ImportVersion.Status.PUBLISHED)
    version = get_object_or_404(versions, pk=version_id)
    if not version.original_file:
        raise Http404('此版本為「本日無新增資料」確認紀錄，無原始 Excel 檔案可下載。')
    try:
        return FileResponse(version.original_file.open('rb'), as_attachment=True, filename=version.original_name, content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')
    except (FileNotFoundError, OSError):
        raise Http404('原始檔案已不存在，請聯絡管理員。')

def safe_sheet_title(title, used):
    cleaned = INVALID_SHEET_CHARS.sub('_', title).strip(" '") or '工作表'
    candidate = cleaned[:31]
    counter = 2
    while candidate in used:
        suffix = f'_{counter}'
        candidate = cleaned[:31 - len(suffix)] + suffix
        counter += 1
    used.add(candidate)
    return candidate


def build_template_workbook(project, include_samples=False):
    workbook = Workbook()
    workbook.remove(workbook.active)
    brand = project.primary_brand or '品牌'
    names = {'voice': '聲量', 'content': '內文一覽', 'competitor': '競品聲量', 'execution': '平衡置入（選填）'}
    used_titles = set()
    today = timezone.localdate()
    sample_dt = datetime(today.year, today.month, today.day)
    sample_prev = datetime.combine(today - timedelta(days=1), datetime.min.time())
    for kind, headers in HEADERS.items():
        sheet = workbook.create_sheet(safe_sheet_title(names[kind], used_titles))
        columns = list(headers) + ([brand, '競品A', '競品B'] if kind == 'competitor' else []) + ['原文連結', '紀錄ID']
        sheet.append(columns)
        if include_samples:
            if kind == 'voice':
                sheet.append([sample_prev, 'Threads', '品牌討論區', f'{brand} 新品使用心得分享', 18, 1, 0, 0, 0, 'https://www.threads.com/@example/post/sample1', 'V-001'])
                sheet.append([sample_dt, 'PTT', 'Lifeismoney', f'{brand} 售後維修經驗詢問', 9, 0, 1, 0, 0, f'{brand} 售後維修經驗詢問（點此開原文）', 'V-002'])
                sheet['D2'].hyperlink = 'https://www.threads.com/@example/post/sample1'
                sheet['J3'].hyperlink = 'https://www.ptt.cc/bbs/Lifeismoney/M.1700000001.A.001.html'
            elif kind == 'content':
                sheet.append(['Threads', '品牌討論區', f'{brand} 新品使用心得分享', '實際使用兩週，安靜又省電，整體表現很滿意。', '正評', 'https://www.threads.com/@example/post/sample1', 'C-001'])
                sheet.append(['PTT', 'Lifeismoney', f'{brand} 售後維修經驗詢問', '客服排修等了三天，希望能加快處理速度。', '負評', f'{brand} 售後維修經驗詢問（點此開原文）', 'C-002'])
                sheet['C2'].hyperlink = 'https://www.threads.com/@example/post/sample1'
                sheet['F3'].hyperlink = 'https://www.ptt.cc/bbs/Lifeismoney/M.1700000001.A.001.html'
            elif kind == 'competitor':
                sheet.append([sample_dt, 'Dcard', '居家生活', f'{brand} 與競品A、競品B 規格比較', 24, 1, 1, 0, 'https://www.dcard.tw/f/home/p/250000001', 'B-001'])
                sheet['D2'].hyperlink = 'https://www.dcard.tw/f/home/p/250000001'
            elif kind == 'execution':
                sheet.append(['Facebook', '家電好物交流社', f'{brand} 實測功能補充說明', 'buzz_account_01', sample_dt, '補充說明保固登錄與官網客服預約方式，協助消費者快速報修。', '主體好感', '已置入', 'https://www.facebook.com/groups/example/posts/10001', 'E-001'])
                sheet['C2'].hyperlink = 'https://www.facebook.com/groups/example/posts/10001'
        sheet.freeze_panes = 'A2'
        sheet.auto_filter.ref = sheet.dimensions
        for cell in sheet[1]:
            sheet.column_dimensions[cell.column_letter].width = 20
    output = io.BytesIO()
    workbook.save(output)
    output.seek(0)
    return output


@login_required
def download_template(request, project_id):
    project = get_project(request, project_id)
    require_writer(project, request.user)
    output = build_template_workbook(project, include_samples=False)
    return FileResponse(output, as_attachment=True, filename='social-listening-template.xlsx', content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')


@login_required
def download_sample(request, project_id):
    project = get_project(request, project_id)
    require_writer(project, request.user)
    output = build_template_workbook(project, include_samples=True)
    return FileResponse(output, as_attachment=True, filename='social-listening-sample.xlsx', content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')

def csv_safe(value):
    value = str(value if value is not None else '')
    return "'" + value if value.lstrip().startswith(('=', '+', '-', '@', '\t', '\r')) else value


class _Echo:
    def write(self, value):
        return value


@login_required
def export_csv(request, project_id):
    project = get_project(request, project_id)
    version = selected_version(request, project)
    form, rows = filtered_records(request, version, section='export')
    if not form.is_valid():
        return HttpResponse('篩選條件無效。', status=400)
    columns = ['kind', 'date', 'platform', 'board', 'title', 'body', 'account', 'rating', 'replies', 'status', 'url', 'brands']

    def generate():
        writer = csv.writer(_Echo())
        yield '\ufeff'
        yield writer.writerow(['資料類型', '日期', '網站', '版面', '標題', '內文', '帳號', '評價', '回應總數', '狀態', '原文連結', '品牌欄位'])
        for row in rows:
            yield writer.writerow([csv_safe(json.dumps(row.get(k), ensure_ascii=False) if isinstance(row.get(k), dict) else row.get(k, '')) for k in columns])

    response = StreamingHttpResponse(generate(), content_type='text/csv; charset=utf-8')
    response['Content-Disposition'] = f'attachment; filename="social-listening-project-{project.pk}.csv"'
    return response

AUDIT_ACTION_LABELS = {
    'account_saved': '儲存帳號與授權',
    'project_saved': '儲存專案與授權',
    'demo_project_created': '建立 Demo 示範專案',
    'import_staged': '上傳待確認 Excel',
    'import_published': '發布數據版本',
    'import_no_new_data': '確認本日無新增資料',
    'version_restored': '還原歷史版本',
    'record_edited': '手動編輯單篇紀錄',
    'record_unlocked': '解除單篇鎖定',
    'backup_created': '建立系統完整備份',
    'backup_deleted': '刪除系統備份檔',
    'backup_restored': '線上還原系統備份',
    'update_email_sent': '寄送客戶更新通知信',
    'update_email_skipped': '略過客戶更新通知信',
    'update_email_failed': '客戶更新通知信寄送失敗',
    'email_templates_saved': '更新全站信件範本',
    'email_template_test_sent': '寄送測試信成功',
    'email_template_test_failed': '寄送測試信失敗',
    'ai_settings_saved': '更新全站 AI API 設定',
    'ai_analysis_generated': '產生專案 AI 分析草稿',
    'ai_analysis_published': '發布 AI 分析至前台',
    'ai_analysis_unpublished': '從前台隱藏 AI 分析',
    'ai_analysis_failed': 'AI 分析執行失敗',
}

ROLE_LABELS = dict(User.Role.choices)
PERIOD_LABELS = dict(ProjectAIAnalysis.Period.choices)
PROVIDER_LABELS = dict(AISettings.Provider.choices)


def format_audit_event(event, user_map, project_map):
    """將操作紀錄轉為易讀的繁體中文動作名稱與明細摘要（不更動資料庫原始 JSON）。"""
    d = event.details or {}
    action = event.action
    label = AUDIT_ACTION_LABELS.get(action, action)
    parts = []
    if action == 'account_saved':
        uid = d.get('user_id')
        u = user_map.get(uid)
        who = u.display_name if u else (d.get('username') or f'帳號 #{uid}')
        company = (u.company if u else d.get('company')) or ''
        if company:
            parts.append(f'公司：{company}')
        parts.append(f'對象：{who}')
        if 'role' in d:
            parts.append(f'角色：{ROLE_LABELS.get(d["role"], d["role"])}')
        if 'active' in d:
            parts.append('狀態：啟用' if d['active'] else '狀態：停用')
        if 'project_ids' in d:
            pnames = [project_map[pid] for pid in d['project_ids'] if pid in project_map]
            parts.append('授權專案：' + ('、'.join(pnames) if pnames else '無'))
        if 'password_changed' in d:
            parts.append('已變更密碼' if d['password_changed'] else '未變更密碼')
    elif action == 'project_saved':
        if d.get('name'):
            parts.append(f'專案：{d["name"]}')
        if 'active' in d:
            parts.append('狀態：啟用' if d['active'] else '狀態：停用')
        if 'member_ids' in d:
            parts.append(f'授權成員：{len(d["member_ids"])} 位')
    elif action == 'demo_project_created':
        if d.get('name'):
            parts.append(f'專案：{d["name"]}')
        if d.get('version'):
            parts.append(f'版本：{str(d["version"])[:8]}')
    elif action == 'import_staged':
        if d.get('version'):
            parts.append(f'版本：{str(d["version"])[:8]}')
        counts = d.get('counts') or {}
        parts.append(f'品牌聲量 {counts.get("voice", 0)} 筆／競品 {counts.get("competitor", 0)} 筆／平衡置入 {counts.get("execution", 0)} 筆')
    elif action == 'import_published':
        if d.get('version'):
            parts.append(f'版本：{str(d["version"])[:8]}')
        summary_bits = [f'新增 {d.get("added", 0)}', f'修改 {d.get("changed", 0)}', f'移除 {d.get("removed", 0)}', f'未變動 {d.get("unchanged", 0)}']
        if d.get('preserved'):
            summary_bits.append(f'保留舊資料 {d["preserved"]}')
        if d.get('preserved_optional'):
            summary_bits.append(f'沿用既有平衡置入 {d["preserved_optional"]}')
        if d.get('locked_preserved'):
            summary_bits.append(f'保留人工鎖定 {d["locked_preserved"]}')
        parts.append('／'.join(summary_bits) + ' 筆')
    elif action == 'import_no_new_data':
        if d.get('checked_date'):
            parts.append(f'確認日期：{d["checked_date"]}')
        if d.get('version'):
            parts.append(f'版本：{str(d["version"])[:8]}')
        parts.append(f'沿用既有紀錄 {d.get("unchanged", 0)} 筆')
    elif action == 'record_edited':
        if d.get('title'):
            parts.append(f'文章：{d["title"]}')
        if d.get('changed'):
            parts.append('異動：' + '、'.join(d['changed']))
    elif action == 'record_unlocked':
        if d.get('title'):
            parts.append(f'文章：{d["title"]}')
        parts.append('已解除欄位鎖定')
    elif action == 'backup_created':
        if d.get('filename'):
            parts.append(f'檔案：{d["filename"]}')
        if d.get('size_bytes'):
            parts.append(f'大小：{max(1, round(d["size_bytes"] / 1024))} KB')
    elif action == 'backup_deleted':
        if d.get('filename'):
            parts.append(f'檔案：{d["filename"]}')
    elif action == 'backup_restored':
        if d.get('source'):
            parts.append(f'來源：{d["source"]}')
        if d.get('pre_snapshot'):
            parts.append(f'還原前快照：{d["pre_snapshot"]}')
    elif action == 'version_restored':
        prev = str(d.get('previous') or '')[:8] or '無'
        curr = str(d.get('version') or '')[:8]
        parts.append(f'由版本 {prev} 切換至 {curr}')
    elif action == 'update_email_sent':
        parts.append(f'成功寄送給 {d.get("sent", 0)}／{d.get("total", 0)} 位專案客戶')
    elif action == 'update_email_skipped':
        parts.append(f'尚未設定 SMTP（原定通知 {d.get("total", 0)} 位客戶）')
    elif action == 'update_email_failed':
        parts.append(f'寄送失敗（原定通知 {d.get("total", 0)} 位客戶）')
    elif action == 'email_templates_saved':
        parts.append('還原為系統預設範本' if d.get('reset_default') else '已更新通知信與密碼重設信範本')
    elif action == 'email_template_test_sent':
        tpl_label = '忘記密碼重設信' if d.get('template') == 'reset' else '專案數據更新通知信'
        parts.append(f'範本：{tpl_label} · 收件人：{d.get("to", "")}')
    elif action == 'email_template_test_failed':
        tpl_label = '忘記密碼重設信' if d.get('template') == 'reset' else '專案數據更新通知信'
        parts.append(f'範本：{tpl_label} · 收件人：{d.get("to", "")}')
        if d.get('error'):
            parts.append(f'原因：{d["error"]}')
    elif action == 'ai_settings_saved':
        parts.append('狀態：啟用' if d.get('enabled') else '狀態：停用')
        if d.get('provider'):
            parts.append(f'供應商：{PROVIDER_LABELS.get(d["provider"], d["provider"])}')
        if d.get('model'):
            parts.append(f'模型：{d["model"]}')
        if d.get('key_updated'):
            parts.append('已更新 API 金鑰')
    elif action == 'ai_analysis_generated':
        parts.append(f'範圍：{PERIOD_LABELS.get(d.get("period", ""), d.get("period", ""))}')
        if d.get('model'):
            parts.append(f'模型：{d["model"]}')
        if d.get('prompt_tokens') or d.get('output_tokens'):
            parts.append(f'Token：輸入 {d.get("prompt_tokens", 0)}／輸出 {d.get("output_tokens", 0)}')
        if d.get('estimated_cost'):
            parts.append(f'預估費用：USD ${d["estimated_cost"]}')
    elif action == 'ai_analysis_published':
        parts.append(f'已公開至專案總覽（範圍：{PERIOD_LABELS.get(d.get("period", ""), d.get("period", ""))}）')
    elif action == 'ai_analysis_unpublished':
        p_label = PERIOD_LABELS.get(d.get('period', ''), '')
        parts.append(f'已暫時從專案前台隱藏（範圍：{p_label}）' if p_label else '已暫時從專案前台隱藏')
    elif action == 'ai_analysis_failed':
        parts.append(f'範圍：{PERIOD_LABELS.get(d.get("period", ""), d.get("period", ""))}')
        if d.get('error'):
            parts.append(f'原因：{d["error"]}')
    else:
        parts.append(json.dumps(d, ensure_ascii=False))
    return {'event': event, 'action_label': label, 'summary': ' · '.join(parts)}


@manager_required
def audit(request):
    events = AuditEvent.objects.select_related('actor', 'project')
    page = Paginator(events, 30).get_page(request.GET.get('page'))
    user_ids, project_ids = set(), set()
    for ev in page.object_list:
        d = ev.details or {}
        if d.get('user_id'):
            user_ids.add(d['user_id'])
        for pid in d.get('project_ids') or []:
            project_ids.add(pid)
    user_map = {u.pk: u for u in User.objects.filter(pk__in=user_ids)} if user_ids else {}
    project_map = dict(Project.objects.filter(pk__in=project_ids).values_list('pk', 'name')) if project_ids else {}
    entries = [format_audit_event(ev, user_map, project_map) for ev in page.object_list]
    return render(request, 'listening/audit.html', {'page_group': 'audit', 'page': page, 'entries': entries})


@manager_required
def email_templates(request):
    """管理員後台信件範本設定頁：自訂客戶更新通知信與忘記密碼重設信，並提供測試寄信。"""
    tpl_cfg = EmailTemplateSettings.get_solo()
    if request.method == 'POST' and request.POST.get('mode') == 'reset_defaults':
        tpl_cfg.update_subject = DEFAULT_UPDATE_SUBJECT
        tpl_cfg.update_body = DEFAULT_UPDATE_BODY
        tpl_cfg.reset_subject = DEFAULT_RESET_SUBJECT
        tpl_cfg.reset_body = DEFAULT_RESET_BODY
        tpl_cfg.updated_by = request.user
        tpl_cfg.save()
        AuditEvent.objects.create(actor=request.user, action='email_templates_saved', details={'reset_default': True})
        messages.success(request, '已將所有信件範本還原為系統預設格式。')
        return redirect('email_templates')

    form = EmailTemplateSettingsForm(request.POST or None, instance=tpl_cfg)
    if request.method == 'POST' and form.is_valid():
        saved = form.save(commit=False)
        saved.updated_by = request.user
        saved.save()
        AuditEvent.objects.create(actor=request.user, action='email_templates_saved', details={'reset_default': False})
        messages.success(request, '信件範本已儲存，下次寄送通知信與密碼重設信將立即套用。')
        return redirect('email_templates')

    test_form = EmailTestForm(initial={'recipient': request.user.email or ''})
    smtp_mode = 'SSL' if settings.EMAIL_USE_SSL else ('TLS' if settings.EMAIL_USE_TLS else '無加密')
    return render(request, 'listening/email_templates.html', {
        'page_group': 'email_templates',
        'form': form,
        'test_form': test_form,
        'tpl_cfg': tpl_cfg,
        'smtp_configured': bool(settings.EMAIL_HOST),
        'smtp_host': settings.EMAIL_HOST,
        'smtp_port': settings.EMAIL_PORT,
        'smtp_mode': smtp_mode,
        'default_from_email': settings.DEFAULT_FROM_EMAIL,
        'update_vars': UPDATE_TEMPLATE_VARIABLES,
        'reset_vars': RESET_TEMPLATE_VARIABLES,
    })


@manager_required
@require_POST
def email_templates_test(request):
    """使用目前儲存的信件範本寄送測試信，驗證 SMTP 連線與排版。"""
    tpl_cfg = EmailTemplateSettings.get_solo()
    form = EmailTestForm(request.POST)
    if not form.is_valid():
        messages.error(request, '請輸入有效的測試收件信箱。')
        return redirect('email_templates')
    res = send_template_test_email(
        tpl_cfg,
        form.cleaned_data['template_kind'],
        form.cleaned_data['recipient'],
        request.user,
    )
    if res['status'] == 'sent':
        messages.success(request, f"測試信（{res['kind_label']}）已成功寄送至 {res['to']}，請至信箱查收。")
    else:
        messages.error(request, f"測試信寄送失敗：{res['error']}")
    return redirect('email_templates')


@manager_required
def api_settings(request):
    """管理員全站 AI API 設定頁（支援四家供應商卡片、即時讀取模型清單、分模型單價與思考程度）。"""
    cfg = AISettings.get_solo()
    form = AISettingsForm(request.POST or None, instance=cfg)
    if request.method == 'POST' and form.is_valid():
        cfg = form.save(commit=False)
        prov = cfg.provider
        model = (cfg.model_name or '').strip()
        base_url = (cfg.base_url or '').strip()
        in_price = form.cleaned_data.get('input_price_per_million')
        out_price = form.cleaned_data.get('output_price_per_million')

        # 更新該供應商的獨立設定（保留其他供應商已儲存的金鑰與模型）
        all_cfgs = dict(cfg.provider_configs or {})
        prov_entry = get_provider_config(cfg, prov)
        raw_key = form.cleaned_data.get('api_key', '').strip()
        key_updated = False
        if raw_key:
            prov_entry['api_key_encrypted'] = encrypt_secret(raw_key)
            prov_entry['api_key_hint'] = mask_secret(raw_key)
            key_updated = True
        prov_entry['model'] = model
        prov_entry['base_url'] = base_url
        all_cfgs[prov] = prov_entry
        cfg.provider_configs = all_cfgs

        # 同步至目前使用中欄位以維持相容性
        cfg.api_key_encrypted = prov_entry['api_key_encrypted']
        cfg.api_key_hint = prov_entry['api_key_hint']
        cfg.model_name = model
        cfg.base_url = base_url
        cfg.input_price_per_million = in_price if in_price is not None else 0
        cfg.output_price_per_million = out_price if out_price is not None else 0

        # 依「供應商:模型」記憶單價（同時合併前端切換模型時暫存的單價）
        prices = dict(cfg.model_prices or {})
        raw_prices_json = request.POST.get('prices_json', '').strip()
        if raw_prices_json:
            try:
                incoming = json.loads(raw_prices_json)
                if isinstance(incoming, dict):
                    for k, v in incoming.items():
                        if isinstance(k, str) and ':' in k and isinstance(v, dict):
                            prices[k] = {
                                'in': float(v['in']) if v.get('in') not in (None, '') else None,
                                'out': float(v['out']) if v.get('out') not in (None, '') else None,
                            }
            except (ValueError, TypeError):
                pass
        if model and (in_price is not None or out_price is not None):
            prices[f'{prov}:{model}'] = {
                'in': float(in_price) if in_price is not None else None,
                'out': float(out_price) if out_price is not None else None,
            }
        cfg.model_prices = prices
        cfg.updated_by = request.user
        cfg.save()
        AuditEvent.objects.create(
            actor=request.user,
            action='ai_settings_saved',
            details={'enabled': cfg.enabled, 'provider': cfg.provider, 'model': cfg.model_name, 'thinking': cfg.thinking_level, 'key_updated': key_updated},
        )
        messages.success(request, 'AI API 設定已加密儲存。')
        return redirect('api_settings')
    payload = build_settings_payload(cfg)
    return render(request, 'listening/api_settings.html', {
        'page_group': 'api_settings',
        'form': form,
        'cfg': cfg,
        'ai_payload': payload,
        'providers': payload['providers'],
    })


@manager_required
def api_settings_models(request):
    """向指定 AI 供應商即時查詢可用模型清單（供設定頁下拉選單使用）。"""
    provider = request.GET.get('provider', '').strip()
    if provider not in AISettings.Provider.values:
        return JsonResponse({'error': '無效的供應商代碼。'}, status=400)
    cfg = AISettings.get_solo()
    try:
        models = list_provider_models(cfg, provider)
        return JsonResponse({'provider': provider, 'models': models})
    except AIError as exc:
        return JsonResponse({'error': str(exc)}, status=400)


@manager_required
@require_POST
def api_settings_test(request):
    """測試目前儲存的 AI API 連線與模型回應。"""
    cfg = AISettings.get_solo()
    try:
        res = test_ai_connection(cfg)
        messages.success(request, f"AI 連線測試成功！模型回應：「{res['reply']}」（輸入 {res['prompt_tokens']}／輸出 {res['output_tokens']} tokens）")
    except AIError as exc:
        messages.error(request, str(exc))
    return redirect('api_settings')


@manager_required
def project_ai(request, project_id):
    """專案專屬 AI 分析設定頁：依本週／本月／本季獨立產生草稿並審閱發布，前台僅顯示有發布的分頁。"""
    project = get_project(request, project_id)
    cfg = AISettings.get_solo()
    period_order = (ProjectAIAnalysis.Period.WEEK, ProjectAIAnalysis.Period.MONTH, ProjectAIAnalysis.Period.QUARTER)
    requested_period = (request.POST.get('period') or request.GET.get('period') or '').strip()
    active_period = requested_period if requested_period in period_order else ProjectAIAnalysis.Period.MONTH

    analyses_by_period = {a.period: a for a in ProjectAIAnalysis.objects.filter(project=project)}
    analysis = analyses_by_period.get(active_period)
    analyze_form = ProjectAIAnalyzeForm(
        request.POST if request.POST.get('mode') == 'analyze' else None,
        initial={'period': active_period},
    )
    publish_form = ProjectAIPublishForm(
        request.POST if request.POST.get('mode') == 'publish' else None,
        initial={
            'summary': (analysis.draft_summary or analysis.published_summary) if analysis else '',
            'alerts': (analysis.draft_alerts or analysis.published_alerts) if analysis else '',
        },
    )
    if request.method == 'POST':
        mode = request.POST.get('mode')
        if mode == 'analyze' and analyze_form.is_valid():
            chosen_period = analyze_form.cleaned_data['period']
            try:
                run_project_ai_analysis(project, chosen_period, request.user)
                messages.success(request, f'「{PERIOD_LABELS.get(chosen_period, chosen_period)}」AI 分析草稿已產生！請先檢視並依需求調整內容，確認無誤後按「確認發布至前台」。')
                return redirect(f"{reverse('project_ai', args=[project.pk])}?period={chosen_period}")
            except ValidationError as exc:
                messages.error(request, '；'.join(exc.messages))
                active_period = chosen_period
        elif mode == 'publish' and publish_form.is_valid():
            date_from = analysis.draft_date_from if analysis else None
            date_to = analysis.draft_date_to if analysis else None
            if not date_from or not date_to:
                date_from, date_to = period_bounds(active_period, timezone.localdate())
            publish_project_ai_analysis(
                project,
                publish_form.cleaned_data['summary'],
                publish_form.cleaned_data['alerts'],
                active_period,
                date_from,
                date_to,
                request.user,
            )
            messages.success(request, f'「{PERIOD_LABELS.get(active_period, active_period)}」AI 分析結果已發布至專案「聲量總覽」前台！')
            return redirect('project_data', project_id=project.pk)
        elif mode == 'unpublish':
            unpublish_project_ai_analysis(project, request.user, period=active_period)
            messages.success(request, f'已將「{PERIOD_LABELS.get(active_period, active_period)}」的 AI 分析分頁暫時從前台隱藏。')
            return redirect(f"{reverse('project_ai', args=[project.pk])}?period={active_period}")

    period_tabs = []
    for p_code in period_order:
        item = analyses_by_period.get(p_code)
        if item and item.published:
            status_text, status_cls = '顯示中', 'ok'
        elif item and ((item.draft_summary or '').strip() or (item.draft_alerts or '').strip()):
            status_text, status_cls = '有草稿', 'draft'
        else:
            status_text, status_cls = '未建立', 'none'
        period_tabs.append({
            'code': p_code,
            'label': PERIOD_LABELS[p_code],
            'active': p_code == active_period,
            'status_text': status_text,
            'status_cls': status_cls,
        })

    return render(request, 'listening/project_ai.html', {
        **nav_context(request, project),
        'section': 'ai',
        'cfg': cfg,
        'active_period': active_period,
        'active_period_label': PERIOD_LABELS[active_period],
        'period_tabs': period_tabs,
        'analysis': analysis,
        'analyze_form': analyze_form,
        'publish_form': publish_form,
    })


@manager_required
def backups(request):
    """管理員後台「系統備份與還原」頁：管理近 5 天自動備份、一鍵手動備份／下載與線上還原。"""
    items = list_backups()
    return render(request, 'listening/backups.html', {
        'page_group': 'backups',
        'backups': items,
        'retention_days': settings.BACKUP_RETENTION_DAYS,
        'max_upload_mb': settings.MAX_BACKUP_UPLOAD_BYTES // (1024 * 1024),
        'upload_form': BackupUploadRestoreForm(actor=request.user),
        'server_form': BackupRestoreVerifyForm(actor=request.user),
    })


@manager_required
@require_POST
def backup_create(request):
    """管理員於後台一鍵立即建立完整備份（資料庫＋原始 Excel 與截圖）。"""
    result = create_backup(kind='manual', actor=request.user)
    size_kb = max(1, round(result['size_bytes'] / 1024))
    messages.success(request, f"已建立完整備份：{result['filename']}（{size_kb} KB）。")
    return redirect('backups')


@manager_required
def backup_download(request, filename):
    """下載指定的伺服器端完整備份 .zip 檔（供異地保存）。"""
    try:
        path = safe_backup_path(filename)
    except ValidationError:
        raise Http404
    if not path.exists():
        raise Http404('找不到指定的備份檔。')
    return FileResponse(path.open('rb'), as_attachment=True, filename=path.name, content_type='application/zip')


@manager_required
@require_POST
def backup_delete(request, filename):
    """刪除指定的伺服器端備份檔。"""
    try:
        delete_backup(filename, actor=request.user)
        messages.success(request, f'已刪除備份檔：{filename}。')
    except ValidationError as exc:
        messages.error(request, '；'.join(exc.messages))
    return redirect('backups')


def _finish_restore_response(request, result, source_label):
    refreshed = User.objects.filter(pk=request.user.pk, is_active=True).first()
    if refreshed:
        update_session_auth_hash(request, refreshed)
    snap_note = f"（系統已自動保存還原前安全快照：{result['pre_snapshot']}）" if result.get('pre_snapshot') else ''
    messages.success(request, f'已成功從「{source_label}」還原完整系統資料與檔案{snap_note}。')
    return redirect('backups')


@manager_required
@require_POST
def backup_restore_server(request):
    """從伺服器端近 5 天自動備份或手動備份清單直接一鍵線上還原。"""
    filename = (request.POST.get('filename') or '').strip()
    form = BackupRestoreVerifyForm(request.POST, actor=request.user)
    if not form.is_valid():
        items = list_backups()
        return render(request, 'listening/backups.html', {
            'page_group': 'backups',
            'backups': items,
            'retention_days': settings.BACKUP_RETENTION_DAYS,
            'max_upload_mb': settings.MAX_BACKUP_UPLOAD_BYTES // (1024 * 1024),
            'upload_form': BackupUploadRestoreForm(actor=request.user),
            'server_form': form,
            'selected_filename': filename,
        }, status=400)
    try:
        path = safe_backup_path(filename)
        if not path.exists():
            raise ValidationError('找不到指定的伺服器端備份檔。')
        result = restore_backup(path, actor=request.user, source_label=path.name, create_pre_snapshot=True)
        return _finish_restore_response(request, result, path.name)
    except ValidationError as exc:
        messages.error(request, '還原失敗：' + '；'.join(exc.messages))
        return redirect('backups')


@manager_required
@require_POST
def backup_restore_upload(request):
    """從管理員電腦上傳 .zip 完整備份檔直接線上匯入還原。"""
    form = BackupUploadRestoreForm(request.POST, request.FILES, actor=request.user)
    if not form.is_valid():
        items = list_backups()
        return render(request, 'listening/backups.html', {
            'page_group': 'backups',
            'backups': items,
            'retention_days': settings.BACKUP_RETENTION_DAYS,
            'max_upload_mb': settings.MAX_BACKUP_UPLOAD_BYTES // (1024 * 1024),
            'upload_form': form,
            'server_form': BackupRestoreVerifyForm(actor=request.user),
        }, status=400)
    uploaded = form.cleaned_data['backup_file']
    try:
        result = restore_backup(uploaded, actor=request.user, source_label=uploaded.name, create_pre_snapshot=True)
        return _finish_restore_response(request, result, uploaded.name)
    except ValidationError as exc:
        form.add_error('backup_file', exc)
        items = list_backups()
        return render(request, 'listening/backups.html', {
            'page_group': 'backups',
            'backups': items,
            'retention_days': settings.BACKUP_RETENTION_DAYS,
            'max_upload_mb': settings.MAX_BACKUP_UPLOAD_BYTES // (1024 * 1024),
            'upload_form': form,
            'server_form': BackupRestoreVerifyForm(actor=request.user),
        }, status=400)
