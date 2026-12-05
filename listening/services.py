import hashlib
import logging
from collections import Counter
from difflib import SequenceMatcher
from pathlib import Path
from django.conf import settings
from django.core import mail
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import transaction
from django.utils import timezone
from .email_templates import render_update_email
from .excel import parse_workbook, fingerprint
from .models import AuditEvent, EmailTemplateSettings, ImportVersion, Project, RecordRevision, SentimentAlias, User

logger = logging.getLogger(__name__)
FUZZY_MATCH_THRESHOLD = 0.70

def require_writer(project, actor):
    if not project.can_write(actor):
        raise PermissionDenied('此帳號無法更新這個專案。')

def changes(records, base_version, skipped_kinds=()):
    skipped = set(skipped_kinds or ())
    if base_version:
        qs = base_version.records.exclude(kind__in=skipped) if skipped else base_version.records.all()
        before = {(r['kind'], r['record_key']): r['digest'] for r in qs.values('kind', 'record_key', 'digest')}
    else:
        before = {}
    after = {(r['kind'], r['key']): fingerprint(r['payload']) for r in records}
    return {'added': sum(k not in before for k in after), 'changed': sum(k in before and before[k] != v for k, v in after.items()), 'removed': sum(k not in after for k in before), 'unchanged': sum(before.get(k) == v for k, v in after.items())}

def stage_import(project, actor, uploaded):
    require_writer(project, actor)
    if not uploaded.name.lower().endswith('.xlsx'):
        raise ValidationError('僅接受 .xlsx 檔案。')
    aliases = dict(SentimentAlias.objects.filter(project=project).values_list('source', 'target'))
    records, review = parse_workbook(uploaded, aliases, settings.MAX_EXCEL_BYTES, settings.MAX_EXCEL_ROWS)
    digest = hashlib.sha256()
    for chunk in uploaded.chunks():
        digest.update(chunk)
    uploaded.seek(0)
    version = None
    try:
        with transaction.atomic():
            locked = Project.objects.select_for_update().get(pk=project.pk)
            require_writer(locked, actor)
            version = ImportVersion(project=locked, created_by=actor, original_name=Path(uploaded.name.replace('\\', '/')).name[:240], file_sha256=digest.hexdigest(), base_version=locked.current_version, staged_data=records, review=review, summary=changes(records, locked.current_version, skipped_kinds=review.get('skipped_optional') or ()))
            version.original_file.save(version.original_name, uploaded, save=False)
            version.save()
            AuditEvent.objects.create(project=locked, actor=actor, action='import_staged', details={'version': str(version.pk), 'counts': review['counts']})
            return version
    except Exception:
        if version and version.original_file:
            version.original_file.delete(save=False)
        raise

def _similarity_text(kind, payload):
    """組合用於判斷小幅修改或全新資料的比對文本。"""
    if kind == 'execution':
        return f"{payload.get('title', '')}\n{payload.get('body', '')}".strip()
    return f"{payload.get('title', '')}\n{payload.get('body', '')[:200]}".strip()


def _match_fuzzy_updates(added_new, missing_old):
    """針對同日同平台（平衡置入再加同帳號）且相似度達門檻的紀錄，視為小幅修改更新（以新版覆蓋舊版）。"""
    unmatched_new = list(added_new)
    preserved_old = []
    fuzzy_matched_count = 0
    for old_obj in missing_old:
        old_payload = old_obj.payload
        old_date = old_obj.date.isoformat()
        old_text = _similarity_text(old_obj.kind, old_payload)
        best_idx, best_ratio = None, 0.0
        for idx, rec in enumerate(unmatched_new):
            if rec['kind'] != old_obj.kind:
                continue
            new_payload = rec['payload']
            if new_payload.get('date') != old_date or new_payload.get('platform') != old_obj.platform:
                continue
            if old_obj.kind == 'execution' and new_payload.get('account', '') != old_payload.get('account', ''):
                continue
            new_text = _similarity_text(rec['kind'], new_payload)
            if not old_text or not new_text:
                continue
            ratio = SequenceMatcher(None, old_text, new_text).ratio()
            if ratio > best_ratio:
                best_ratio = ratio
                best_idx = idx
        if best_idx is not None and best_ratio >= FUZZY_MATCH_THRESHOLD:
            unmatched_new.pop(best_idx)
            fuzzy_matched_count += 1
        else:
            preserved_old.append(old_obj)
    return preserved_old, fuzzy_matched_count


def send_project_update_notifications(project, version, actor):
    """發布後逐封獨立寄送更新通知給該專案有權限且啟用中的客戶帳號，不影響發布流程。"""
    recipients = list(
        project.members.filter(is_active=True, role=User.Role.CUSTOMER)
        .exclude(email='')
        .order_by('pk')
    )
    if not recipients:
        return {'status': 'no_recipients', 'sent': 0, 'total': 0}
    if not settings.EMAIL_HOST:
        AuditEvent.objects.create(
            project=project,
            actor=actor,
            action='update_email_skipped',
            details={'reason': 'smtp_unconfigured', 'total': len(recipients), 'version': str(version.pk)},
        )
        return {'status': 'unconfigured', 'sent': 0, 'total': len(recipients)}

    date_from = version.review.get('date_from') or '—'
    date_to = version.review.get('date_to') or '—'
    counts = version.review.get('counts') or {}
    project_url = f'{settings.PUBLIC_URL}/projects/{project.pk}/'
    published_str = timezone.localtime(version.published_at).strftime('%Y/%m/%d %H:%M') if version.published_at else ''
    tpl_cfg = EmailTemplateSettings.get_solo()

    messages_to_send = []
    for user in recipients:
        subject, body = render_update_email(
            tpl_cfg,
            customer_name=user.display_name,
            project_name=project.name,
            published_at=published_str,
            date_from=date_from,
            date_to=date_to,
            voice_count=counts.get('voice', 0),
            competitor_count=counts.get('competitor', 0),
            execution_count=counts.get('execution', 0),
            project_url=project_url,
        )
        messages_to_send.append(
            mail.EmailMessage(
                subject=subject,
                body=body,
                from_email=settings.DEFAULT_FROM_EMAIL,
                to=[user.email],
            )
        )

    sent = 0
    try:
        with mail.get_connection(fail_silently=False) as connection:
            sent = connection.send_messages(messages_to_send) or 0
        AuditEvent.objects.create(
            project=project,
            actor=actor,
            action='update_email_sent',
            details={'sent': sent, 'total': len(recipients), 'version': str(version.pk)},
        )
        return {'status': 'sent', 'sent': sent, 'total': len(recipients)}
    except (OSError, ValueError) as exc:
        logger.exception('Project update notification email failed for project %s.', project.pk)
        AuditEvent.objects.create(
            project=project,
            actor=actor,
            action='update_email_failed',
            details={'total': len(recipients), 'version': str(version.pk), 'error': str(exc)[:200]},
        )
        return {'status': 'failed', 'sent': sent, 'total': len(recipients)}


@transaction.atomic
def publish_import(version, actor, mappings, confirm_removed=False, keep_existing=False):
    project = Project.objects.select_for_update().get(pk=version.project_id)
    require_writer(project, actor)
    version = ImportVersion.objects.select_for_update().get(pk=version.pk, project=project)
    if version.status != ImportVersion.Status.DRAFT:
        raise ValidationError('此版本已發布，不能重複發布。')
    if project.current_version_id != version.base_version_id:
        raise ValidationError('其他人已更新此專案，請重新上傳並比對最新版本。')
    records = version.staged_data
    choices = set(['正評', '負評', '複合', '一般']) | set(SentimentAlias.objects.filter(project=project).values_list('target', flat=True))
    for item in version.review.get('ratings', []):
        source = item['source']
        target = mappings.get(source)
        if not target or target not in choices | {source} or len(target) > 100:
            raise ValidationError(f'請確認「{source}」的評價分類。')
    for record in records:
        payload = record['payload']
        if record['kind'] == 'voice' and payload['original_rating'] in mappings:
            payload['rating'] = mappings[payload['original_rating']]
    skipped_kinds = set((version.review or {}).get('skipped_optional') or ())
    summary = changes(records, project.current_version, skipped_kinds=skipped_kinds)
    if summary['removed'] and not keep_existing and not confirm_removed:
        raise ValidationError('新版缺少舊紀錄，請先確認移除範圍。')

    preserved_skipped = (
        list(project.current_version.records.filter(kind__in=skipped_kinds))
        if skipped_kinds and project.current_version
        else []
    )
    preserved_old = []
    fuzzy_updated = 0
    if keep_existing and project.current_version and summary['removed']:
        after_keys = {(r['kind'], r['key']) for r in records}
        base_qs = project.current_version.records.exclude(kind__in=skipped_kinds) if skipped_kinds else project.current_version.records.all()
        base_records = list(base_qs)
        base_keys = {(obj.kind, obj.record_key) for obj in base_records}
        added_new = [r for r in records if (r['kind'], r['key']) not in base_keys]
        missing_old = [obj for obj in base_records if (obj.kind, obj.record_key) not in after_keys]
        preserved_old, fuzzy_updated = _match_fuzzy_updates(added_new, missing_old)
        summary = {
            'added': max(0, summary['added'] - fuzzy_updated),
            'changed': summary['changed'] + fuzzy_updated,
            'removed': 0,
            'unchanged': summary['unchanged'],
            'preserved': len(preserved_old),
        }
    if preserved_skipped:
        summary = {**summary, 'preserved_optional': len(preserved_skipped)}

    revisions = []
    if records:
        desired = [(record['kind'], record['key'], fingerprint(record['payload']), record['payload']) for record in records]
        existing = {}
        key_list = list({key for _, key, _, _ in desired})
        for i in range(0, len(key_list), 1000):
            for obj in RecordRevision.objects.filter(project=project, record_key__in=key_list[i:i + 1000]):
                existing[(obj.kind, obj.record_key, obj.digest)] = obj
        to_create, seen_new = [], set()
        for kind, key, digest, payload in desired:
            triple = (kind, key, digest)
            if triple not in existing and triple not in seen_new:
                seen_new.add(triple)
                to_create.append(RecordRevision(
                    project=project,
                    kind=kind,
                    record_key=key,
                    digest=digest,
                    date=payload['date'],
                    platform=payload['platform'],
                    rating=payload.get('rating', ''),
                    payload=payload,
                ))
        if to_create:
            RecordRevision.objects.bulk_create(to_create, batch_size=1000, ignore_conflicts=True)
            new_keys = list({obj.record_key for obj in to_create})
            for i in range(0, len(new_keys), 1000):
                for obj in RecordRevision.objects.filter(project=project, record_key__in=new_keys[i:i + 1000]):
                    existing[(obj.kind, obj.record_key, obj.digest)] = obj
        revisions = [existing[(kind, key, digest)] for kind, key, digest, _ in desired]

    preserved_all = preserved_old + preserved_skipped
    if preserved_all:
        seen_ids = {obj.pk for obj in revisions}
        for old_obj in preserved_all:
            if old_obj.pk not in seen_ids:
                revisions.append(old_obj)
                seen_ids.add(old_obj.pk)
        # 保留舊資料（含未附平衡置入分頁時自動保留的既有紀錄）合併後，同步重算該版本的總筆數與涵蓋日期
        merged_review = dict(version.review or {})
        merged_review['counts'] = dict(Counter(obj.kind for obj in revisions))
        merged_dates = [obj.date.isoformat() for obj in revisions]
        merged_review['date_from'] = min(merged_dates, default='')
        merged_review['date_to'] = max(merged_dates, default='')
        version.review = merged_review

    version.records.set(revisions)
    version.status = ImportVersion.Status.PUBLISHED
    version.published_at = timezone.now()
    version.staged_data = []
    version.summary = summary
    version.save(update_fields=['status', 'published_at', 'staged_data', 'summary', 'review'])
    for source, target in mappings.items():
        if source in {r['source'] for r in version.review.get('ratings', [])}:
            SentimentAlias.objects.update_or_create(project=project, source=source, defaults={'target': target})
    project.current_version = version
    project.save(update_fields=['current_version'])
    AuditEvent.objects.create(project=project, actor=actor, action='import_published', details={'version': str(version.pk), **summary})
    return version

@transaction.atomic
def restore_version(version, actor):
    project = Project.objects.select_for_update().get(pk=version.project_id)
    require_writer(project, actor)
    if version.status != ImportVersion.Status.PUBLISHED:
        raise ValidationError('只能還原曾經發布的版本。')
    previous = str(project.current_version_id or '')
    project.current_version = version
    project.save(update_fields=['current_version'])
    AuditEvent.objects.create(project=project, actor=actor, action='version_restored', details={'previous': previous, 'version': str(version.pk)})
