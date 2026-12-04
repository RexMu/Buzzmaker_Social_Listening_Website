#!/bin/sh
# Run from the project directory. Keep an additional copy off this NAS.
set -eu
umask 077
backup_base=${1:-./backups}
backup_dir="$backup_base/$(date +%Y%m%d-%H%M%S)"
mkdir -p "$backup_dir"
completed=0
cleanup() {
  if [ "$completed" -ne 1 ]; then
    rm -rf "$backup_dir"
  fi
}
trap cleanup EXIT INT TERM
docker compose exec -T db sh -c 'pg_dump -U "$POSTGRES_USER" -d "$POSTGRES_DB" -Fc' > "$backup_dir/database.dump.partial"
docker compose exec -T web tar -C /app/private-media -czf - . > "$backup_dir/uploads.tar.gz.partial"
mv "$backup_dir/database.dump.partial" "$backup_dir/database.dump"
mv "$backup_dir/uploads.tar.gz.partial" "$backup_dir/uploads.tar.gz"
completed=1
printf '%s\n' "$backup_dir"
