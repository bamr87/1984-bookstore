# 1984 Bookstore: the web app, the API, the staff workbench and the back office (gunicorn), and the same
# image runs the task worker (celery worker) and the schedule (celery beat). Data lives in Postgres and
# Redis; uploaded files in /data/media (mount a volume there).
#
#   docker build --build-arg GIT_SHA=$(git rev-parse HEAD) --build-arg BUILT_AT=$(date -u +%FT%TZ) -t 1984-bookstore .

FROM python:3.14-slim AS build
ENV PIP_DISABLE_PIP_VERSION_CHECK=1 PIP_NO_CACHE_DIR=1
WORKDIR /src
COPY pyproject.toml README.md LICENSE ./
COPY src ./src
RUN python -m venv /opt/venv \
 && /opt/venv/bin/pip install --upgrade pip \
 && /opt/venv/bin/pip install '.[scan,graph]'

FROM python:3.14-slim
ARG GIT_SHA=""
ARG BUILT_AT=""
ENV PATH=/opt/venv/bin:$PATH PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 \
    APP_ENV=production LOG_FORMAT=json PORT=8040 WEB_CONCURRENCY=3 \
    BOOKSTORE_STATIC_ROOT=/app/staticfiles BOOKSTORE_MEDIA_ROOT=/data/media BOOKSTORE_BEHIND_PROXY=true \
    GIT_SHA=$GIT_SHA BUILT_AT=$BUILT_AT
COPY --from=build /opt/venv /opt/venv
WORKDIR /app
# Static files are collected at build time with the production storage (hashed names, compressed). The
# values below exist only for this step: production settings refuse to load without them, and collectstatic
# touches no database.
RUN BOOKSTORE_SECRET_KEY=build-only-not-a-secret-0000000000000000000000 BOOKSTORE_ALLOWED_HOSTS=build \
    BOOKSTORE_SITE_URL=https://build.invalid DATABASE_URL=postgres://build@127.0.0.1/build \
    python -m bookstore collectstatic --noinput -v0 \
 && useradd --system --uid 10001 --home /data bookstore \
 && mkdir -p /data/media && chown -R bookstore /data
USER bookstore
VOLUME ["/data"]
EXPOSE 8040
HEALTHCHECK --interval=30s --timeout=3s --start-period=20s \
  CMD python -c "import os, urllib.request; urllib.request.urlopen(f'http://127.0.0.1:{os.environ.get(\"PORT\", \"8040\")}/healthz', timeout=2)"
# Migrations run as their own step before this starts (compose's `migrate` service, or `bookstore migrate`).
# Each request is logged once, as JSON, by the app itself (UPS-OPS-11), so gunicorn's access log stays off.
CMD ["sh", "-c", "exec gunicorn bookstore.wsgi:application --bind 0.0.0.0:${PORT} --workers ${WEB_CONCURRENCY} --threads 4 --worker-class gthread --timeout 60 --graceful-timeout 30 --max-requests 2000 --max-requests-jitter 200 --error-logfile -"]
