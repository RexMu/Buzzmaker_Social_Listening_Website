#!/bin/sh
set -eu
python manage.py migrate --noinput
exec gunicorn config.wsgi:application --bind 0.0.0.0:2004 \
  --workers "${GUNICORN_WORKERS:-2}" --threads "${GUNICORN_THREADS:-2}" \
  --timeout 180 --max-requests 1000 --max-requests-jitter 100 \
  --access-logfile - --error-logfile -
