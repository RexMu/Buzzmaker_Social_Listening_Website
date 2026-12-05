#!/bin/sh
# 每日自動備份排程腳本（於 backup 容器內執行，預設每天台灣時間 03:00 備份並保留 5 天）
set -eu

BACKUP_HOUR="${BACKUP_HOUR:-3}"
BACKUP_RETENTION_DAYS="${BACKUP_RETENTION_DAYS:-5}"

echo "[backup] 自動備份排程已啟動（每日 ${BACKUP_HOUR}:00 台灣時間執行，保留最近 ${BACKUP_RETENTION_DAYS} 天）"

if [ "${BACKUP_RUN_ON_START:-0}" = "1" ]; then
  echo "[backup] 偵測到 BACKUP_RUN_ON_START=1，立即執行首次備份…"
  python manage.py create_backup --kind auto --keep-days "$BACKUP_RETENTION_DAYS" || echo "[backup] 首次備份失敗，將於下次排程重試。"
fi

while true; do
  SLEEP_SECONDS="$(python - "$BACKUP_HOUR" <<'PY'
import sys
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

hour = max(0, min(23, int(sys.argv[1])))
tz = ZoneInfo('Asia/Taipei')
now = datetime.now(tz)
target = now.replace(hour=hour, minute=0, second=0, microsecond=0)
if target <= now:
    target += timedelta(days=1)
print(max(60, int((target - now).total_seconds())))
PY
)"
  echo "[backup] 距離下次自動備份還有 ${SLEEP_SECONDS} 秒…"
  sleep "$SLEEP_SECONDS" &
  wait $!
  echo "[backup] 開始執行每日自動備份…"
  python manage.py create_backup --kind auto --keep-days "$BACKUP_RETENTION_DAYS" || echo "[backup] 本次自動備份發生錯誤，請檢查紀錄。"
done
