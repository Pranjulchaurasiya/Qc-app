# QC app image - one image for both the API and the live-agent service (see docker-compose.yml).
#   docker build -t qc-app .
#   docker run -p 8000:8000 --env-file .env -v qc-data:/data qc-app
FROM python:3.15-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy

WORKDIR /app

# uv, pinned to the version that wrote uv.lock
COPY --from=ghcr.io/astral-sh/uv:0.13.10 /uv /usr/local/bin/uv

# Dependencies first (cached layer): exact versions from uv.lock, no test tools, PostgreSQL driver included
COPY pyproject.toml uv.lock ./
RUN uv sync --frozen --no-dev --extra postgres --no-install-project

# Application code and database migrations
COPY app ./app
COPY migrations ./migrations
COPY alembic.ini ./

# Run as a normal user; photos / documents / SQLite live on the /data volume
RUN useradd --create-home --uid 10001 qc && mkdir -p /data/storage && chown -R qc:qc /data
USER qc

# Safe defaults for a container - real values come from --env-file / the platform's secrets, never baked in
ENV PATH="/app/.venv/bin:$PATH" \
    STORAGE_DIR=/data/storage \
    DATABASE_URL=sqlite:////data/qc.db \
    AUTH_ENABLED=true \
    SEED_DEMO_DATA=false \
    LOG_FORMAT=json

EXPOSE 8000

# Healthy only when the database is reachable, at the latest migration, and storage is writable
HEALTHCHECK --interval=30s --timeout=5s --start-period=30s --retries=3 \
    CMD python -c "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8000/ready', timeout=4).status == 200 else 1)"

CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000", "--proxy-headers", "--no-access-log"]
