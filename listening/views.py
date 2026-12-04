import csv
import hashlib
import hmac
import io
import json
from collections import Counter
from datetime import date, timedelta
from functools import wraps
from urllib.parse import urlencode
from django.conf import settings
from django.contrib import messages
from django.contrib.auth import login, update_session_auth_hash
from django.contrib.auth.decorators import login_required
from django.contrib.auth.forms import AuthenticationForm
from django.contrib.auth.views import PasswordResetView
from django.core.exceptions import PermissionDenied, ValidationError
from django.core.paginator import Paginator
from django.db import connection, transaction
from django.db.models import Min, Max, F
from django.http import FileResponse, Http404, HttpResponse, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.utils.http import url_has_allowed_host_and_scheme
from django.views.decorators.http import require_POST
from openpyxl import Workbook
from .excel import ExcelError, HEADERS
from .forms import AccountForm, FilterForm, ProjectForm, ReviewForm, UploadForm
from .models import AuditEvent, ImportVersion, LoginAttempt, Project, User
from .services import publish_import, require_writer, restore_version, stage_import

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

def login_view(request):
    if request.user.is_authenticated:
        return redirect('projects')
    form = AuthenticationForm(request, data=request.POST or None)
    if request.method == 'POST':
        key = hmac.new(settings.SECRET_KEY.encode(), (request.POST.get('username', '').casefold()[:150] + '|' + request.META.get('REMOTE_ADDR', '')).encode(), hashlib.sha256).hexdigest()
        now = timezone.now()
        attempt, _ = LoginAttempt.objects.get_or_create(key=key, defaults={'started_at': now})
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
    return render(request, 'registration/login.html', {'form': form, 'next': request.GET.get('next', request.POST.get('next', ''))})

class ConfiguredPasswordResetView(PasswordResetView):
    template_name = 'registration/password_reset_form.html'
    email_template_name = 'registration/password_reset_email.txt'
    subject_template_name = 'registration/password_reset_subject.txt'
    def form_valid(self, form):
        if not settings.EMAIL_HOST:
            form.add_error(None, '尚未啟用寄信服務，請聯絡管理員重設密碼。')
            return self.form_invalid(form)
        try:
            return super().form_valid(form)
        except (OSError, ValueError):
            form.add_error(None, '寄信服務暫時無法使用，請聯絡管理員。')
            return self.form_invalid(form)

def health(request):
    try:
        with connection.cursor() as cursor:
            cursor.execute('SELECT 1')
        return JsonResponse({'status': 'ok'})
    except Exception:
        return JsonResponse({'status': 'unavailable'}, status=503)

@login_required
def projects(request):
    items = Project.objects.visible_to(request.user).select_related('current_version').order_by('-active', 'name')
    return render(request, 'listening/projects.html', {**nav_context(request), 'projects': items})

@manager_required
def project_edit(request, project_id=None):
    project = get_object_or_404(Project, pk=project_id) if project_id else None
    form = ProjectForm(request.POST or None, instance=project)
    if request.method == 'POST' and form.is_valid():
        with transaction.atomic():
            project = form.save()
            project.members.set(form.cleaned_data['members'])
            AuditEvent.objects.create(actor=request.user, project=project, action='project_saved', details={'name': project.name})
        messages.success(request, '專案與授權已儲存。')
        return redirect('projects')
    return render(request, 'listening/edit.html', {**nav_context(request), 'form': form, 'title': '編輯專案' if project else '新增專案', 'eyebrow': 'PROJECT MANAGEMENT'})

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
            AuditEvent.objects.create(actor=request.user, action='account_saved', details={'user_id': account.pk, 'role': account.role, 'active': account.is_active})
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

def filtered_records(request, version):
    records = version.records.all() if version else None
    bounds = records.aggregate(first=Min('date'), last=Max('date')) if records is not None else {'first': None, 'last': None}
    end = bounds['last'] or timezone.localdate()
    defaults = {'start': date(end.year, 1, 1).isoformat(), 'end': end.isoformat(), 'period': 'month'}
    values = {**defaults, **request.GET.dict()}
    platforms = sorted(set(records.values_list('platform', flat=True))) if records is not None else []
    ratings = sorted(set(records.values_list('rating', flat=True))) if records is not None else []
    form = FilterForm(values, platforms=platforms, ratings=ratings)
    result = []
    if form.is_valid() and records is not None:
        filters = form.cleaned_data
        records = records.filter(date__gte=filters['start'], date__lte=filters['end'])
        if filters['platform']:
            records = records.filter(platform=filters['platform'])
        if filters['rating']:
            records = records.filter(rating=filters['rating'])
        for record in records.order_by('-date', '-pk'):
            payload = record.payload
            if filters['search'] and filters['search'].casefold() not in ' '.join(str(payload.get(k, '')) for k in ('title', 'body', 'account', 'board')).casefold():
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
    form, rows = filtered_records(request, version)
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
    context = {**nav_context(request, project), 'section': section, 'section_title': titles[section], 'version': version, 'version_arg': urlencode({'version': version.pk}) if version and version.pk != project.current_version_id else '', 'filter': form, 'page': page, 'query': query.urlencode(), 'chart': chart, 'stats': {'voice': len(voice), 'replies': sum(r['replies'] for r in voice), 'negative': rating_counts['負評'], 'execution': len(execution)}, 'platforms': platform_counts.most_common(), 'ratings': rating_counts.most_common(), 'brands': brand_counts.most_common()}
    return render(request, 'listening/dashboard.html', context, status=200 if form.is_valid() else 400)

@login_required
def record_detail(request, project_id, record_id):
    project = get_project(request, project_id)
    version = selected_version(request, project)
    if not version:
        raise Http404
    record = get_object_or_404(version.records, pk=record_id, project=project)
    return render(request, 'listening/record.html', {**nav_context(request, project), 'record': record, 'data': record.payload, 'version': version})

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

@login_required
def download_template(request, project_id):
    project = get_project(request, project_id)
    require_writer(project, request.user)
    workbook = Workbook()
    workbook.remove(workbook.active)
    names = {'voice': project.primary_brand + '聲量', 'content': project.primary_brand + '內文一覽', 'competitor': '競品聲量', 'execution': '平衡置入'}
    for kind, headers in HEADERS.items():
        sheet = workbook.create_sheet(names[kind][:31])
        columns = list(headers) + ([project.primary_brand, '競品A', '競品B'] if kind == 'competitor' else []) + ['原文連結', '紀錄ID']
        sheet.append(columns)
        sheet.freeze_panes = 'A2'
        sheet.auto_filter.ref = sheet.dimensions
        for cell in sheet[1]:
            sheet.column_dimensions[cell.column_letter].width = 20
    output = io.BytesIO()
    workbook.save(output)
    output.seek(0)
    return FileResponse(output, as_attachment=True, filename='social-listening-template.xlsx', content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')

def csv_safe(value):
    value = str(value if value is not None else '')
    return "'" + value if value.lstrip().startswith(('=', '+', '-', '@', '\t', '\r')) else value

@login_required
def export_csv(request, project_id):
    project = get_project(request, project_id)
    version = selected_version(request, project)
    form, rows = filtered_records(request, version)
    if not form.is_valid():
        return HttpResponse('篩選條件無效。', status=400)
    response = HttpResponse(content_type='text/csv; charset=utf-8')
    response['Content-Disposition'] = 'attachment; filename="social-listening.csv"'
    response.write('\ufeff')
    writer = csv.writer(response)
    columns = ['kind', 'date', 'platform', 'board', 'title', 'body', 'account', 'rating', 'replies', 'status', 'url', 'brands']
    writer.writerow(['資料類型', '日期', '網站', '版面', '標題', '內文', '帳號', '評價', '回應總數', '狀態', '原文連結', '品牌欄位'])
    for row in rows:
        writer.writerow(csv_safe(json.dumps(row.get(k), ensure_ascii=False) if isinstance(row.get(k), dict) else row.get(k, '')) for k in columns)
    return response

@manager_required
def audit(request):
    events = AuditEvent.objects.select_related('actor', 'project')
    return render(request, 'listening/audit.html', {'page_group': 'audit', 'page': Paginator(events, 30).get_page(request.GET.get('page'))})
