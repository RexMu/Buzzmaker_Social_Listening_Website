import csv
import hashlib
import hmac
import io
import json
import logging
import re
from collections import Counter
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
from .demo import create_demo_project
from .excel import ExcelError, HEADERS
from .forms import AccountForm, FilterForm, ProjectForm, ReviewForm, UploadForm
from .models import AuditEvent, ImportVersion, LoginAttempt, Project, User
from .services import publish_import, require_writer, restore_version, stage_import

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
    items = list(Project.objects.visible_to(request.user).select_related('current_version').order_by('-active', 'name'))
    if request.user.role == User.Role.CUSTOMER and not request.user.is_manager and len(items) == 1:
        return redirect('project_data', project_id=items[0].pk)
    return render(request, 'listening/projects.html', {**nav_context(request), 'projects': items})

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
        return redirect('projects')
    return render(request, 'listening/edit.html', {**nav_context(request), 'form': form, 'title': '編輯專案' if project else '新增專案', 'eyebrow': 'PROJECT MANAGEMENT'})


@manager_required
@require_POST
def project_create_demo(request):
    project, _ = create_demo_project(request.user)
    messages.success(request, f'已建立示範專案「{project.name}」並自動發布近 4 個月模擬數據。')
    return redirect('project_data', project_id=project.pk)

@manager_required
def accounts(request):
    users = User.objects.prefetch_related('projects').order_by('username')
    page = Paginator(users, 25).get_page(request.GET.get('page'))
    return render(request, 'listening/accounts.html', {'page_group': 'accounts', 'page': page})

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
            AuditEvent.objects.create(actor=request.user, action='account_saved', details={'user_id': account.pk, 'role': account.role, 'active': account.is_active, 'project_ids': sorted(account.projects.values_list('pk', flat=True)), 'password_changed': bool(form.cleaned_data['password'])})
        if account.pk == request.user.pk and form.cleaned_data['password']:
            update_session_auth_hash(request, account)
        messages.success(request, '帳號與專案授權已儲存。')
        return redirect('accounts')
    return render(request, 'listening/edit.html', {'page_group': 'accounts', 'form': form, 'title': '編輯帳號與授權' if account else '新增帳號', 'eyebrow': 'ACCESS MANAGEMENT'})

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
    stats = {
        'voice': voice_total,
        'replies': replies_total,
        'avg_replies': round(replies_total / voice_total, 1) if voice_total else 0,
        'positive': pos_count,
        'negative': neg_count,
        'pos_rate': round(pos_count * 100 / voice_total) if voice_total else 0,
        'neg_rate': round(neg_count * 100 / voice_total) if voice_total else 0,
        'execution': len(execution),
    }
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
        'platforms': platform_counts.most_common(),
        'platforms_ranked': platforms_ranked,
        'ratings': rating_counts.most_common(),
        'ratings_ranked': ratings_ranked,
        'brands': brand_counts.most_common(),
        'brands_ranked': brands_ranked,
    }
    return render(request, 'listening/dashboard.html', context, status=200 if form.is_valid() else 400)

@login_required
def record_detail(request, project_id, record_id):
    project = get_project(request, project_id)
    version = selected_version(request, project)
    if not version:
        raise Http404
    record = get_object_or_404(version.records, pk=record_id, project=project)
    version_arg = urlencode({'version': version.pk}) if version.pk != project.current_version_id else ''
    return render(request, 'listening/record.html', {**nav_context(request, project), 'record': record, 'data': record.payload, 'version': version, 'version_arg': version_arg})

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
    return render(request, 'listening/upload.html', {**nav_context(request, project), 'form': form, 'section': 'upload'})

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
            publish_import(version, request.user, form.mappings(), form.cleaned_data['confirm_removed'])
            messages.success(request, '新版本已發布，客戶現在可以查看更新後的資料。')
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
    names = {'voice': brand + '聲量', 'content': brand + '內文一覽', 'competitor': '競品聲量', 'execution': '平衡置入'}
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
                sheet.append([sample_dt, 'PTT', 'Lifeismoney', f'{brand} 售後維修經驗詢問', 9, 0, 1, 0, 0, 'https://www.ptt.cc/bbs/Lifeismoney/M.1700000001.A.001.html', 'V-002'])
                sheet['D2'].hyperlink = 'https://www.threads.com/@example/post/sample1'
                sheet['D3'].hyperlink = 'https://www.ptt.cc/bbs/Lifeismoney/M.1700000001.A.001.html'
            elif kind == 'content':
                sheet.append(['Threads', '品牌討論區', f'{brand} 新品使用心得分享', '實際使用兩週，安靜又省電，整體表現很滿意。', '正評', 'https://www.threads.com/@example/post/sample1', 'C-001'])
                sheet.append(['PTT', 'Lifeismoney', f'{brand} 售後維修經驗詢問', '客服排修等了三天，希望能加快處理速度。', '負評', 'https://www.ptt.cc/bbs/Lifeismoney/M.1700000001.A.001.html', 'C-002'])
                sheet['C2'].hyperlink = 'https://www.threads.com/@example/post/sample1'
                sheet['C3'].hyperlink = 'https://www.ptt.cc/bbs/Lifeismoney/M.1700000001.A.001.html'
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

@manager_required
def audit(request):
    events = AuditEvent.objects.select_related('actor', 'project')
    return render(request, 'listening/audit.html', {'page_group': 'audit', 'page': Paginator(events, 30).get_page(request.GET.get('page'))})
