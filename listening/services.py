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
from .excel import canonical_url, fingerprint, parse_workbook
from .models import (
    AuditEvent,
    EmailTemplateSettings,
    ImportVersion,
    Project,
    RecordOverride,
    RecordRevision,
    RecordScreenshot,
    SentimentAlias,
    User,
)

logger = logging.getLogger(__name__)
FUZZY_MATCH_THRESHOLD = 0.70
MAX_RECORD_SCREENSHOTS = 5
MAX_SCREENSHOT_BYTES = 10 * 1024 * 1024


def compute_alt_url_key(kind, url_value):
    """計算套用人工修改後連結時對應的備用 record_key，避免日後 Excel 改填新連結而被誤判為新文章。"""
    if kind not in (RecordRevision.Kind.VOICE, RecordRevision.Kind.COMPETITOR):
        return ''
    canon = canonical_url(url_value or '')
    if not canon:
        return ''
    base = fingerprint([kind, ['url', canon]])
    return fingerprint([base, 1])


def _load_override_maps(project):
    """載入專案所有單篇人工修訂鎖定表，建立主鍵與備用連結鍵索引。"""
    by_primary, by_alt = {}, {}
    for ov in RecordOverride.objects.filter(project=project):
        by_primary[(ov.kind, ov.record_key)] = ov
        if ov.alt_record_key:
            by_alt[(ov.kind, ov.alt_record_key)] = ov
    return by_primary, by_alt


def _has_locked_fields(ov):
    return bool(ov.url_locked or ov.rating_locked or ov.body_locked)


def apply_overrides_to_records(project, records):
    """將專案已手動鎖定之欄位套用至即將匯入的紀錄，並統一對齊 record_key 防止重複建立。"""
    by_primary, by_alt = _load_override_maps(project)
    if not by_primary:
        return records, 0
    locked_hits = 0
    output = []
    for rec in records:
        kind = rec['kind']
        key = rec['key']
        ov = by_primary.get((kind, key)) or by_alt.get((kind, key))
        if not ov:
            output.append(rec)
            continue
        payload = dict(rec['payload'])
        if ov.url_locked:
            payload['url'] = ov.url
        if ov.rating_locked and kind in (RecordRevision.Kind.VOICE, RecordRevision.Kind.EXECUTION):
            payload['rating'] = ov.rating
        if ov.body_locked and kind in (RecordRevision.Kind.VOICE, RecordRevision.Kind.EXECUTION):
            payload['body'] = ov.body
        if _has_locked_fields(ov):
            locked_hits += 1
        output.append({'kind': kind, 'key': ov.record_key, 'payload': payload})
    return output, locked_hits


def detect_image_format(data):
    """透過檔案開頭特徵碼（magic bytes）驗證圖片真實格式，僅允許 PNG／JPEG／WebP。"""
    if data.startswith(b'\x89PNG\r\n\x1a\n'):
        return 'image/png', 'png'
    if data.startswith(b'\xff\xd8\xff'):
        return 'image/jpeg', 'jpg'
    if len(data) >= 12 and data[:4] == b'RIFF' and data[8:12] == b'WEBP':
        return 'image/webp', 'webp'
    return None, None


def validate_screenshot_upload(uploaded):
    """驗證上傳截圖之大小與真實格式，回傳 (content_type, extension, size_bytes)。"""
    size = getattr(uploaded, 'size', None)
    if size is not None and size > MAX_SCREENSHOT_BYTES:
        raise ValidationError('單張截圖大小不可超過 10 MB。')
    uploaded.seek(0)
    raw = uploaded.read(MAX_SCREENSHOT_BYTES + 1)
    uploaded.seek(0)
    if not raw:
        raise ValidationError('截圖檔案為空，請重新選擇。')
    if len(raw) > MAX_SCREENSHOT_BYTES:
        raise ValidationError('單張截圖大小不可超過 10 MB。')
    content_type, ext = detect_image_format(raw[:16])
    if not content_type:
        raise ValidationError('僅支援 PNG、JPG 或 WebP 格式的圖片截圖。')
    return content_type, ext, len(raw)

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
    records, review = parse_workbook(
        uploaded,
        aliases,
        settings.MAX_EXCEL_BYTES,
        settings.MAX_EXCEL_ROWS,
        reference_date=timezone.localdate(),
    )
    preview_records, locked_hits = apply_overrides_to_records(project, records)
    if locked_hits:
        review = {**review, 'locked_count': locked_hits}
    digest = hashlib.sha256()
    for chunk in uploaded.chunks():
        digest.update(chunk)
    uploaded.seek(0)
    version = None
    try:
        with transaction.atomic():
            locked = Project.objects.select_for_update().get(pk=project.pk)
            require_writer(locked, actor)
            version = ImportVersion(
                project=locked,
                created_by=actor,
                original_name=Path(uploaded.name.replace('\\', '/')).name[:240],
                file_sha256=digest.hexdigest(),
                base_version=locked.current_version,
                staged_data=records,
                review=review,
                summary=changes(preview_records, locked.current_version, skipped_kinds=review.get('skipped_optional') or ()),
            )
            version.original_file.save(version.original_name, uploaded, save=False)
            version.save()
            AuditEvent.objects.create(project=locked, actor=actor, action='import_staged', details={'version': str(version.pk), 'counts': review['counts']})
            return version
    except Exception:
        if version and version.original_file:
            version.original_file.delete(save=False)
        raise


@transaction.atomic
def publish_no_new_data(project, actor):
    """確認本日無新增輿情資料：沿用既有全部紀錄（或於空白專案建立 0 筆版本），將更新日期推進至今日。"""
    locked = Project.objects.select_for_update().get(pk=project.pk)
    require_writer(locked, actor)
    today_iso = timezone.localdate().isoformat()
    prev = locked.current_version
    if prev:
        prev_records = list(prev.records.all())
        prev_review = dict(prev.review or {})
        counts = dict(Counter(obj.kind for obj in prev_records))
        existing_dates = [obj.date.isoformat() for obj in prev_records]
        date_from = prev_review.get('date_from') or min(existing_dates, default=today_iso)
        prev_date_to = prev_review.get('date_to') or max(existing_dates, default='')
        date_to = max(prev_date_to, today_iso) if prev_date_to else today_iso
        orig_name = f'本日無新增資料確認（{today_iso}，沿用前版）'
    else:
        prev_records = []
        counts = {}
        date_from = today_iso
        date_to = today_iso
        orig_name = f'本日無新增資料確認（{today_iso}，尚無紀錄）'

    review = {
        'counts': counts,
        'date_from': date_from,
        'date_to': date_to,
        'no_new_data': True,
        'checked_date': today_iso,
        'warnings': [],
        'date_warnings': [],
        'date_warning_total': 0,
        'ratings': [],
        'skipped_optional': [],
        'sheets': {},
    }
    summary = {
        'added': 0,
        'changed': 0,
        'removed': 0,
        'unchanged': len(prev_records),
        'no_new_data': True,
    }
    version = ImportVersion.objects.create(
        project=locked,
        original_file='',
        original_name=orig_name,
        file_sha256=fingerprint(['no_new_data', locked.pk, today_iso, str(prev.pk) if prev else '', timezone.now().isoformat()]),
        created_by=actor,
        published_at=timezone.now(),
        status=ImportVersion.Status.PUBLISHED,
        base_version=prev,
        staged_data=[],
        review=review,
        summary=summary,
    )
    if prev_records:
        version.records.set(prev_records)
    locked.current_version = version
    locked.save(update_fields=['current_version'])
    AuditEvent.objects.create(
        project=locked,
        actor=actor,
        action='import_no_new_data',
        details={'version': str(version.pk), 'checked_date': today_iso, 'unchanged': len(prev_records)},
    )
    return version


@transaction.atomic
def save_record_override(project, record, actor, *, url=None, rating=None, body=None, new_screenshots=(), delete_screenshot_ids=()):
    """儲存單篇紀錄之人工修訂（連結／評價／內文／截圖）並鎖定已編輯欄位，同時即時更新目前版本紀錄。"""
    locked = Project.objects.select_for_update().get(pk=project.pk)
    require_writer(locked, actor)
    current_version = locked.current_version
    if not current_version or not current_version.records.filter(pk=record.pk).exists():
        raise ValidationError('僅可編輯目前最新已發布版本中的紀錄。')

    # 先驗證新連結格式（允許空白代表清空連結）
    cleaned_url = None
    if url is not None:
        cleaned_url = url.strip()
        if cleaned_url and not canonical_url(cleaned_url):
            raise ValidationError('原文連結格式無效，請輸入 http:// 或 https:// 開頭的完整網址。')

    cleaned_rating = None
    if rating is not None and record.kind in (RecordRevision.Kind.VOICE, RecordRevision.Kind.EXECUTION):
        cleaned_rating = rating.strip()
        if len(cleaned_rating) > 100:
            raise ValidationError('評價名稱不可超過 100 字。')

    cleaned_body = None
    if body is not None and record.kind in (RecordRevision.Kind.VOICE, RecordRevision.Kind.EXECUTION):
        cleaned_body = body.strip()

    # 驗證上傳截圖
    validated_uploads = []
    for upload_file in new_screenshots or ():
        content_type, ext, size_bytes = validate_screenshot_upload(upload_file)
        validated_uploads.append((upload_file, content_type, ext, size_bytes))

    override, _ = RecordOverride.objects.select_for_update().get_or_create(
        project=locked,
        kind=record.kind,
        record_key=record.record_key,
    )

    delete_ids = {str(sid) for sid in (delete_screenshot_ids or ()) if sid}
    existing_shots = list(override.screenshots.all())
    to_delete = [s for s in existing_shots if str(s.pk) in delete_ids]
    remaining_count = len(existing_shots) - len(to_delete)
    if remaining_count + len(validated_uploads) > MAX_RECORD_SCREENSHOTS:
        raise ValidationError(f'單篇最多僅可上傳 {MAX_RECORD_SCREENSHOTS} 張截圖（目前保留 {remaining_count} 張，欲新增 {len(validated_uploads)} 張）。')

    payload = dict(record.payload)
    changed_fields = []

    if cleaned_url is not None and (override.url_locked or cleaned_url != payload.get('url', '')):
        override.url_locked = True
        override.url = cleaned_url
        payload['url'] = cleaned_url
        changed_fields.append('連結')

    if cleaned_rating is not None and (override.rating_locked or cleaned_rating != payload.get('rating', '')):
        override.rating_locked = True
        override.rating = cleaned_rating
        payload['rating'] = cleaned_rating
        changed_fields.append('評價')

    if cleaned_body is not None and (override.body_locked or cleaned_body != payload.get('body', '')):
        override.body_locked = True
        override.body = cleaned_body
        payload['body'] = cleaned_body
        changed_fields.append('內文')

    alt_key = compute_alt_url_key(record.kind, override.url) if override.url_locked else ''
    override.alt_record_key = alt_key if alt_key and alt_key != override.record_key else ''
    override.updated_by = actor
    override.save()

    # 先刪除標記移除之截圖，再儲存新截圖
    for shot in to_delete:
        if shot.image:
            shot.image.delete(save=False)
        shot.delete()
    if to_delete:
        changed_fields.append(f'移除截圖 {len(to_delete)} 張')

    created_shots = []
    try:
        for upload_file, content_type, ext, size_bytes in validated_uploads:
            shot = RecordScreenshot(
                override=override,
                original_name=Path((upload_file.name or f'screenshot.{ext}').replace('\\', '/')).name[:240],
                content_type=content_type,
                extension=ext,
                size_bytes=size_bytes,
                uploaded_by=actor,
            )
            shot.image.save(f'{shot.pk}.{ext}', upload_file, save=False)
            shot.save()
            created_shots.append(shot)
    except Exception:
        for shot in created_shots:
            if shot.image:
                shot.image.delete(save=False)
        raise
    if created_shots:
        changed_fields.append(f'新增截圖 {len(created_shots)} 張')

    # 建立或取得對應的新 RecordRevision 並替換於目前版本（保留歷史舊版本快照不變）
    new_digest = fingerprint(payload)
    new_rev, _ = RecordRevision.objects.get_or_create(
        project=locked,
        kind=record.kind,
        record_key=record.record_key,
        digest=new_digest,
        defaults={
            'date': record.date,
            'platform': payload.get('platform', record.platform),
            'rating': payload.get('rating', ''),
            'payload': payload,
        },
    )
    if new_rev.pk != record.pk:
        current_version.records.remove(record)
        current_version.records.add(new_rev)

    # 若完全無鎖定欄位且無任何截圖，清除空的 RecordOverride
    if not _has_locked_fields(override) and not override.screenshots.exists():
        override.delete()
        override = None

    AuditEvent.objects.create(
        project=locked,
        actor=actor,
        action='record_edited',
        details={
            'record_id': new_rev.pk,
            'kind': record.kind,
            'title': str(payload.get('title', ''))[:80],
            'changed': changed_fields,
        },
    )
    return new_rev, override


@transaction.atomic
def unlock_record_override(project, record, actor):
    """解除單篇紀錄的欄位鎖定，讓日後新上傳 Excel 可重新更新連結／評價／內文（已上傳截圖仍保留）。"""
    locked = Project.objects.select_for_update().get(pk=project.pk)
    require_writer(locked, actor)
    ov = RecordOverride.objects.select_for_update().filter(
        project=locked,
        kind=record.kind,
        record_key=record.record_key,
    ).first()
    if not ov:
        return False
    ov.url_locked = False
    ov.rating_locked = False
    ov.body_locked = False
    ov.alt_record_key = ''
    ov.updated_by = actor
    if not ov.screenshots.exists():
        ov.delete()
    else:
        ov.save(update_fields=['url_locked', 'rating_locked', 'body_locked', 'alt_record_key', 'updated_by', 'updated_at'])
    AuditEvent.objects.create(
        project=locked,
        actor=actor,
        action='record_unlocked',
        details={'record_id': record.pk, 'kind': record.kind, 'title': str(record.payload.get('title', ''))[:80]},
    )
    return True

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
    # 套用已手動鎖定之單篇欄位（連結／評價／內文），確保新上傳不覆蓋人工修訂且鍵值對齊不重複
    records, locked_preserved = apply_overrides_to_records(project, records)
    skipped_kinds = set((version.review or {}).get('skipped_optional') or ())
    summary = changes(records, project.current_version, skipped_kinds=skipped_kinds)
    if locked_preserved:
        summary = {**summary, 'locked_preserved': locked_preserved}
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
            **({'locked_preserved': locked_preserved} if locked_preserved else {}),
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
