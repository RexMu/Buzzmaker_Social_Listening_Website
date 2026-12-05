"""全站完整備份與線上還原服務（打包資料庫快照與私有媒體檔，支援 SQLite 與 PostgreSQL 16）。"""
import io
import json
import os
import re
import shutil
import tempfile
import zipfile
from datetime import datetime, timedelta
from pathlib import Path
from django.conf import settings
from django.core import serializers
from django.core.exceptions import ValidationError
from django.core.management.color import no_style
from django.db import connection, transaction
from django.utils import timezone
from .models import (
    AISettings,
    AuditEvent,
    EmailTemplateSettings,
    ImportVersion,
    Membership,
    Project,
    ProjectAIAnalysis,
    RecordOverride,
    RecordRevision,
    RecordScreenshot,
    SentimentAlias,
    User,
)

BACKUP_FORMAT_VERSION = 1
BACKUP_APP_ID = 'buzzmaker-social-listening'
BACKUP_NAME_RE = re.compile(r'^buzzmaker-backup-(\d{8}-\d{6})-(auto|manual|pre-restore)\.zip$')
MAX_ZIP_ENTRIES = 20000
MAX_ZIP_UNCOMPRESSED_BYTES = 1024 * 1024 * 1024  # 1 GB 防解壓炸彈上限

# 依相依順序定義所有需納入備份與還原的業務模型（排除暫態的 LoginAttempt）
BACKUP_MODELS = (
    User,
    Project,
    Membership,
    RecordRevision,
    ImportVersion,
    SentimentAlias,
    RecordOverride,
    RecordScreenshot,
    AISettings,
    ProjectAIAnalysis,
    EmailTemplateSettings,
    AuditEvent,
)

# 清空資料表時的反相依順序（避免外鍵衝突）
DELETE_MODELS = (
    RecordScreenshot,
    RecordOverride,
    ProjectAIAnalysis,
    AuditEvent,
    SentimentAlias,
    ImportVersion,
    RecordRevision,
    Membership,
    Project,
    AISettings,
    EmailTemplateSettings,
    User,
)

KIND_LABELS = {
    'auto': '每日自動備份',
    'manual': '手動備份',
    'pre-restore': '還原前安全快照',
}


def backup_root():
    root = Path(settings.BACKUP_ROOT)
    root.mkdir(parents=True, exist_ok=True)
    return root


def safe_backup_path(filename):
    """僅允許存取備份目錄內符合命名規則的 .zip 備份檔，杜絕路徑穿越。"""
    name = Path(str(filename or '')).name
    if not BACKUP_NAME_RE.match(name):
        raise ValidationError('無效的備份檔名稱。')
    root = backup_root().resolve()
    target = (root / name).resolve()
    if target.parent != root:
        raise ValidationError('無效的備份檔路徑。')
    return target


def _safe_media_relpath(raw_path):
    """驗證 zip 內 media/ 路徑不包含絕對路徑或 .. 穿越。"""
    normalized = raw_path.replace('\\', '/')
    if not normalized.startswith('media/'):
        return None
    rel = normalized[len('media/'):]
    if not rel or rel.endswith('/') or rel.startswith('/'):
        return None
    parts = Path(rel).parts
    if any(p in ('', '.', '..') for p in parts):
        raise ValidationError(f'備份檔包含不安全的媒體路徑：{raw_path}')
    return Path(*parts)


def create_backup(kind='manual', actor=None, keep_days=None):
    """建立完整備份 .zip（內含 manifest.json、data.json 與 private-media/ 所有檔案），採原子寫入。"""
    if kind not in KIND_LABELS:
        raise ValidationError('不支援的備份類型。')
    root = backup_root()
    now_local = timezone.localtime()
    stamp = now_local.strftime('%Y%m%d-%H%M%S')
    filename = f'buzzmaker-backup-{stamp}-{kind}.zip'
    target = root / filename
    # 若同一秒重複觸發，微調檔名避免覆蓋
    counter = 1
    while target.exists():
        stamp_alt = (now_local + timedelta(seconds=counter)).strftime('%Y%m%d-%H%M%S')
        filename = f'buzzmaker-backup-{stamp_alt}-{kind}.zip'
        target = root / filename
        counter += 1

    # 在同一資料庫交易快照內序列化全部業務模型
    serialized_items = []
    counts = {}
    with transaction.atomic():
        for model in BACKUP_MODELS:
            qs = model.objects.all().order_by('pk')
            raw_json = serializers.serialize('json', qs)
            parsed = json.loads(raw_json)
            serialized_items.extend(parsed)
            counts[model._meta.model_name] = len(parsed)

    media_root = Path(settings.MEDIA_ROOT)
    media_files = []
    if media_root.exists():
        for file_path in sorted(media_root.rglob('*')):
            if file_path.is_file():
                rel = file_path.relative_to(media_root).as_posix()
                media_files.append((file_path, rel))

    manifest = {
        'format_version': BACKUP_FORMAT_VERSION,
        'app': BACKUP_APP_ID,
        'created_at': now_local.isoformat(),
        'kind': kind,
        'counts': counts,
        'media_files': len(media_files),
    }

    partial = root / f'.{filename}.partial'
    try:
        with zipfile.ZipFile(partial, 'w', compression=zipfile.ZIP_DEFLATED, compresslevel=6) as zf:
            zf.writestr('manifest.json', json.dumps(manifest, ensure_ascii=False, indent=2))
            zf.writestr('data.json', json.dumps(serialized_items, ensure_ascii=False))
            for src_path, rel_posix in media_files:
                zf.write(src_path, arcname=f'media/{rel_posix}')
        os.replace(partial, target)
    except Exception:
        if partial.exists():
            partial.unlink(missing_ok=True)
        raise

    if kind == 'auto':
        prune_old_backups(keep_days=keep_days if keep_days is not None else settings.BACKUP_RETENTION_DAYS)

    if actor is not None:
        AuditEvent.objects.create(
            actor=actor,
            action='backup_created',
            details={'filename': filename, 'kind': kind, 'size_bytes': target.stat().st_size, 'counts': counts},
        )
    return {
        'filename': filename,
        'path': target,
        'size_bytes': target.stat().st_size,
        'manifest': manifest,
    }


def prune_old_backups(keep_days=5):
    """清理超過保留天數的每日自動備份（至少保留最新 1 份自動備份以防異常停機後清空）。"""
    keep_days = max(1, int(keep_days))
    root = backup_root()
    cutoff = timezone.localtime() - timedelta(days=keep_days)
    auto_files = []
    for item in root.iterdir():
        if not item.is_file():
            continue
        m = BACKUP_NAME_RE.match(item.name)
        if not m or m.group(2) != 'auto':
            continue
        try:
            dt = datetime.strptime(m.group(1), '%Y%m%d-%H%M%S')
            dt_aware = timezone.make_aware(dt, timezone.get_current_timezone())
        except ValueError:
            continue
        auto_files.append((dt_aware, item))
    auto_files.sort(key=lambda pair: pair[0], reverse=True)
    removed = []
    # 永遠保留最新 1 份自動備份
    for dt_aware, item in auto_files[1:]:
        if dt_aware < cutoff:
            item.unlink(missing_ok=True)
            removed.append(item.name)
    return removed


def list_backups():
    """列出備份目錄內所有合法備份檔（依時間由新到舊排序）。"""
    root = backup_root()
    items = []
    for path in root.iterdir():
        if not path.is_file():
            continue
        m = BACKUP_NAME_RE.match(path.name)
        if not m:
            continue
        stamp_str, kind = m.group(1), m.group(2)
        try:
            dt = timezone.make_aware(datetime.strptime(stamp_str, '%Y%m%d-%H%M%S'), timezone.get_current_timezone())
        except ValueError:
            dt = datetime.fromtimestamp(path.stat().st_mtime, tz=timezone.get_current_timezone())
        manifest = {}
        try:
            with zipfile.ZipFile(path, 'r') as zf:
                if 'manifest.json' in zf.namelist():
                    manifest = json.loads(zf.read('manifest.json').decode('utf-8'))
        except Exception:
            manifest = {}
        counts = manifest.get('counts') or {}
        items.append({
            'filename': path.name,
            'kind': kind,
            'kind_label': KIND_LABELS.get(kind, kind),
            'created_at': dt,
            'size_bytes': path.stat().st_size,
            'projects': counts.get('project', 0),
            'versions': counts.get('importversion', 0),
            'records': counts.get('recordrevision', 0),
            'media_files': manifest.get('media_files', 0),
        })
    items.sort(key=lambda x: x['created_at'], reverse=True)
    return items


def delete_backup(filename, actor=None):
    """刪除指定的伺服器端備份檔。"""
    target = safe_backup_path(filename)
    if not target.exists():
        raise ValidationError('找不到指定的備份檔。')
    target.unlink()
    if actor is not None:
        AuditEvent.objects.create(actor=actor, action='backup_deleted', details={'filename': target.name})


def _validate_and_load_zip(zip_source):
    """驗證備份 .zip 的結構、大小上限與資料合法性，回傳 (manifest, records_json, media_entries)。"""
    try:
        zf = zipfile.ZipFile(zip_source, 'r')
    except zipfile.BadZipFile as exc:
        raise ValidationError('備份檔損毀或不是有效的 .zip 檔案。') from exc

    with zf:
        infos = zf.infolist()
        if len(infos) > MAX_ZIP_ENTRIES:
            raise ValidationError('備份檔內含項目過多，拒絕匯入。')
        total_uncompressed = sum(i.file_size for i in infos)
        if total_uncompressed > MAX_ZIP_UNCOMPRESSED_BYTES:
            raise ValidationError('備份檔解壓後超過上限（1 GB），拒絕匯入。')
        names = set(zf.namelist())
        if 'manifest.json' not in names or 'data.json' not in names:
            raise ValidationError('此檔案缺少 manifest.json 或 data.json，不是本系統的完整備份檔。')

        try:
            manifest = json.loads(zf.read('manifest.json').decode('utf-8'))
        except Exception as exc:
            raise ValidationError('無法解析備份清單（manifest.json）。') from exc
        if manifest.get('app') != BACKUP_APP_ID or manifest.get('format_version') != BACKUP_FORMAT_VERSION:
            raise ValidationError('備份檔版本或應用程式識別不符，無法匯入。')

        try:
            raw_data_bytes = zf.read('data.json')
            raw_list = json.loads(raw_data_bytes.decode('utf-8'))
            if not isinstance(raw_list, list):
                raise ValueError('data.json must be a list')
        except Exception as exc:
            raise ValidationError('無法解析備份資料（data.json）。') from exc

        allowed_model_labels = {f'{m._meta.app_label}.{m._meta.model_name}' for m in BACKUP_MODELS}
        for entry in raw_list:
            if not isinstance(entry, dict) or entry.get('model') not in allowed_model_labels:
                raise ValidationError(f'備份檔包含不允許還原的資料表：{entry.get("model") if isinstance(entry, dict) else "未知"}。')

        # 預先測試反序列化，確保所有欄位皆與目前資料庫結構相容
        try:
            list(serializers.deserialize('json', raw_data_bytes.decode('utf-8')))
        except Exception as exc:
            raise ValidationError(f'備份資料與目前系統結構不相容：{exc}') from exc

        # 檢查並取出媒體檔案清單（驗證路徑無穿越）
        media_items = []
        for info in infos:
            if info.is_dir():
                continue
            rel = _safe_media_relpath(info.filename)
            if rel is not None:
                media_items.append((rel, zf.read(info.filename)))

        return manifest, raw_list, media_items


def _reset_sequences():
    """還原完指定主鍵的資料後，重置資料表自增序號（PostgreSQL 必備，避免後續新增主鍵衝突）。"""
    statements = connection.ops.sequence_reset_sql(no_style(), list(BACKUP_MODELS))
    if statements:
        with connection.cursor() as cursor:
            for sql in statements:
                cursor.execute(sql)


def _replace_media_root(media_items):
    """以備份中的媒體檔案安全替換 MEDIA_ROOT（先寫入暫存目錄成功後再清空替換）。"""
    media_root = Path(settings.MEDIA_ROOT)
    media_root.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory() as tmp_dir:
        staging = Path(tmp_dir)
        for rel_path, content in media_items:
            dest = staging / rel_path
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(content)

        # 清空現有媒體檔案後複製新檔（不刪除 media_root 本身，相容 Docker volume mountpoint）
        for child in list(media_root.iterdir()):
            if child.is_dir():
                shutil.rmtree(child)
            else:
                child.unlink()
        for rel_path, _ in media_items:
            src = staging / rel_path
            dest = media_root / rel_path
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src, dest)


def restore_backup(zip_source, actor=None, source_label='', create_pre_snapshot=True):
    """從 .zip 完整備份還原全站資料庫與私有媒體檔（單一交易保證原子性，失敗自動回滾）。"""
    # 若傳入 Django UploadedFile，先驗證大小
    if hasattr(zip_source, 'size') and zip_source.size and zip_source.size > settings.MAX_BACKUP_UPLOAD_BYTES:
        max_mb = settings.MAX_BACKUP_UPLOAD_BYTES // (1024 * 1024)
        raise ValidationError(f'備份檔案超過線上上傳上限（{max_mb} MB）。')
    if hasattr(zip_source, 'seek'):
        zip_source.seek(0)
        zip_buffer = io.BytesIO(zip_source.read())
        zip_source.seek(0)
        manifest, raw_list, media_items = _validate_and_load_zip(zip_buffer)
    else:
        manifest, raw_list, media_items = _validate_and_load_zip(zip_source)

    # 先確認備份內至少包含一位啟用中的管理員，避免還原後無人能登入
    has_active_manager = any(
        entry.get('model') == 'listening.user'
        and entry.get('fields', {}).get('is_active', False)
        and (entry.get('fields', {}).get('is_superuser', False) or entry.get('fields', {}).get('role') == User.Role.ADMIN)
        for entry in raw_list
    )
    if not has_active_manager:
        raise ValidationError('此備份檔未包含任何啟用中的管理員帳號，為避免系統鎖死已拒絕還原。')

    # 還原前先留一份安全快照，萬一還錯版本仍可救回
    pre_snapshot = None
    if create_pre_snapshot:
        pre_snapshot = create_backup(kind='pre-restore', actor=None)

    # 依模型分組，並在寫入 Project / ImportVersion 時先暫存循環外鍵，兩階段回填
    grouped = {f'{m._meta.app_label}.{m._meta.model_name}': [] for m in BACKUP_MODELS}
    project_current_versions = {}
    version_base_versions = {}
    for entry in raw_list:
        model_label = entry['model']
        copied = {'model': model_label, 'pk': entry['pk'], 'fields': dict(entry['fields'])}
        if model_label == 'listening.project' and copied['fields'].get('current_version'):
            project_current_versions[copied['pk']] = copied['fields']['current_version']
            copied['fields']['current_version'] = None
        elif model_label == 'listening.importversion' and copied['fields'].get('base_version'):
            version_base_versions[copied['pk']] = copied['fields']['base_version']
            copied['fields']['base_version'] = None
        grouped[model_label].append(copied)

    with transaction.atomic():
        # 先斷開循環參照再清空各資料表
        Project.objects.update(current_version=None)
        ImportVersion.objects.update(base_version=None)
        for model in DELETE_MODELS:
            model.objects.all().delete()

        # 按相依順序還原所有物件（含 M2M 關聯）
        for model in BACKUP_MODELS:
            label = f'{model._meta.app_label}.{model._meta.model_name}'
            entries = grouped.get(label) or []
            if not entries:
                continue
            for obj in serializers.deserialize('json', json.dumps(entries, ensure_ascii=False)):
                obj.save()

        # 補回 ImportVersion.base_version 與 Project.current_version 循環外鍵
        for ver_pk, base_pk in version_base_versions.items():
            ImportVersion.objects.filter(pk=ver_pk).update(base_version_id=base_pk)
        for proj_pk, ver_pk in project_current_versions.items():
            Project.objects.filter(pk=proj_pk).update(current_version_id=ver_pk)

        _reset_sequences()

        # 寫入一筆還原紀錄至還原後的系統稽核日誌
        actor_ref = User.objects.filter(pk=actor.pk).first() if actor is not None else None
        AuditEvent.objects.create(
            actor=actor_ref,
            action='backup_restored',
            details={
                'source': source_label or '上傳備份檔',
                'backup_created_at': manifest.get('created_at', ''),
                'pre_snapshot': pre_snapshot['filename'] if pre_snapshot else '',
                'counts': manifest.get('counts') or {},
            },
        )

    # 資料庫交易提交成功後，同步還原私有媒體檔（Excel 原檔與截圖）
    _replace_media_root(media_items)
    return {
        'manifest': manifest,
        'pre_snapshot': pre_snapshot['filename'] if pre_snapshot else '',
        'media_files': len(media_items),
    }
