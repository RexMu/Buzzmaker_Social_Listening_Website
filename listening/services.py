import hashlib
from pathlib import Path
from django.conf import settings
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import transaction
from django.utils import timezone
from .excel import parse_workbook, fingerprint
from .models import AuditEvent, ImportVersion, Project, RecordRevision, SentimentAlias

def require_writer(project, actor):
    if not project.can_write(actor):
        raise PermissionDenied('此帳號無法更新這個專案。')

def changes(records, base_version):
    before = {(r['kind'], r['record_key']): r['digest'] for r in base_version.records.values('kind', 'record_key', 'digest')} if base_version else {}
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
            version = ImportVersion(project=locked, created_by=actor, original_name=Path(uploaded.name.replace('\\', '/')).name[:240], file_sha256=digest.hexdigest(), base_version=locked.current_version, staged_data=records, review=review, summary=changes(records, locked.current_version))
            version.original_file.save(version.original_name, uploaded, save=False)
            version.save()
            AuditEvent.objects.create(project=locked, actor=actor, action='import_staged', details={'version': str(version.pk), 'counts': review['counts']})
            return version
    except Exception:
        if version and version.original_file:
            version.original_file.delete(save=False)
        raise

@transaction.atomic
def publish_import(version, actor, mappings, confirm_removed=False):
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
    summary = changes(records, project.current_version)
    if summary['removed'] and not confirm_removed:
        raise ValidationError('新版缺少舊紀錄，請先確認移除範圍。')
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
    version.records.set(revisions)
    version.status = ImportVersion.Status.PUBLISHED
    version.published_at = timezone.now()
    version.staged_data = []
    version.summary = summary
    version.save(update_fields=['status', 'published_at', 'staged_data', 'summary'])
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
