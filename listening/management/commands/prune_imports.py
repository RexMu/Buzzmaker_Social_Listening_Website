from datetime import timedelta
from django.core.management.base import BaseCommand, CommandError
from django.utils import timezone
from listening.models import ImportVersion, Project, RecordRevision, LoginAttempt

class Command(BaseCommand):
    help = '保留最近 N 天及每月最後一個已發布版本；預設僅列出，不刪除。'
    def add_arguments(self, parser):
        parser.add_argument('--days', type=int, default=30)
        parser.add_argument('--apply', action='store_true')
    def handle(self, *args, **options):
        if options['days'] < 1:
            raise CommandError('--days 必須至少為 1。')
        cutoff = timezone.now() - timedelta(days=options['days'])
        protected = set(Project.objects.exclude(current_version=None).values_list('current_version_id', flat=True))
        monthly = set()
        candidates = []
        for version in ImportVersion.objects.filter(created_at__lt=cutoff).order_by('project_id', '-created_at'):
            key = (version.project_id, timezone.localtime(version.created_at).strftime('%Y-%m'))
            if version.status == ImportVersion.Status.PUBLISHED and key not in monthly:
                monthly.add(key)
                continue
            if version.pk not in protected:
                candidates.append(version)
        self.stdout.write(f'可清理 {len(candidates)} 個版本；目前發布版本與每月版本會保留。')
        if not options['apply']:
            self.stdout.write('僅預覽；確認備份後加上 --apply 執行。')
            return
        for version in candidates:
            storage, name = version.original_file.storage, version.original_file.name
            version.delete()
            if name:
                storage.delete(name)
        RecordRevision.objects.filter(versions__isnull=True).delete()
        LoginAttempt.objects.filter(started_at__lt=timezone.now() - timedelta(days=1)).delete()
        self.stdout.write(self.style.SUCCESS('清理完成。'))
