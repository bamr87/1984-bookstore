# 1984 Bookstore: the web app and API. The database lives in /data (mount a volume there).
FROM python:3.14-slim

ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 \
    BOOKSTORE_DB=/data/bookstore.db PORT=8040 LOG_FORMAT=json

WORKDIR /app
COPY pyproject.toml README.md LICENSE ./
COPY bookstore ./bookstore
RUN pip install --no-cache-dir '.[scan]' \
 && useradd --system --home /data --uid 10001 bookstore \
 && mkdir -p /data && chown bookstore /data

USER bookstore
VOLUME ["/data"]
EXPOSE 8040
HEALTHCHECK --interval=30s --timeout=3s CMD python -c "import urllib.request,os; urllib.request.urlopen(f'http://127.0.0.1:{os.environ[\"PORT\"]}/healthz', timeout=2)"
CMD ["sh", "-c", "exec bookstore serve --host 0.0.0.0 --port ${PORT}"]
