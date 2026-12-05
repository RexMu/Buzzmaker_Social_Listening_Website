"""建立全站完整備份（供每日自動備份容器或排程呼叫）。"""
from django.conf import settings
from django.core.management.base import BaseCommand
from listening.backup_service import create_backup


class Command(BaseCommand):
    help = '建立包含資料庫快照與私有媒體檔的完整備份（.zip），並依保留天數自動清理舊的自動備份。'

    def add_arguments(self, parser):
        parser.add_argument(
            '--kind',
            choices=('auto', 'manual'),
            default='auto',
            help='備份類型（auto 會依保留天數清理舊自動備份；manual 不自動清理）。',
        )
        parser.add_argument(
            '--keep-days',
            type=int,
            default=settings.BACKUP_RETENTION_DAYS,
            help='每日自動備份保留天數（預設 5 天）。',
        )

    def handle(self, *args, **options):
        result = create_backup(kind=options['kind'], actor=None, keep_days=options['keep_days'])
        size_kb = max(1, round(result['size_bytes'] / 1024))
        self.stdout.write(
            self.style.SUCCESS(
                f"已完成備份：{result['filename']}（{size_kb} KB，保留 {options['keep_days']} 天）"
            )
        )
