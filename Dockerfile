FROM python:3.12-slim-bookworm
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PIP_NO_CACHE_DIR=1
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY . .
RUN useradd --uid 10001 --create-home appuser && mkdir -p /app/private-media /app/private-backups /app/staticfiles && \
    DEBUG=1 python manage.py collectstatic --noinput && \
    chown -R appuser:appuser /app/private-media /app/private-backups /app/staticfiles && chmod +x /app/scripts/start.sh /app/scripts/backup-loop.sh
USER appuser
EXPOSE 2004
ENTRYPOINT ["/app/scripts/start.sh"]
