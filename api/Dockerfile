# ibex-api: every backend module in one image.
FROM python:3.12-slim

COPY --from=ghcr.io/astral-sh/uv:0.12 /uv /usr/local/bin/uv

ENV UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_NO_DEV=1 \
    PYTHONUNBUFFERED=1 \
    PATH=/app/.venv/bin:$PATH \
    PLAYWRIGHT_BROWSERS_PATH=/ms-playwright

WORKDIR /app

# curl for health checks; libatomic1 for Lead Finder's scraping stack.
RUN apt-get update && apt-get install -y --no-install-recommends curl libatomic1 \
    && rm -rf /var/lib/apt/lists/*

COPY pyproject.toml uv.lock ./
RUN uv sync --frozen --no-install-project

# Lead Finder: headless Chromium, and the DuckDB extensions it reads Overture Places with.
RUN playwright install --with-deps chromium
RUN python -c "import duckdb; c = duckdb.connect(); [c.execute(f'INSTALL {e}') for e in ('httpfs', 'avro', 'iceberg')]"

COPY ibex_api ./ibex_api
# Ad Studio writes generated images here and serves them from /ad/static.
RUN mkdir -p ibex_api/modules/ad_studio/static

EXPOSE 8000
HEALTHCHECK --interval=30s --timeout=5s --start-period=30s --retries=3 \
    CMD curl -fsS http://127.0.0.1:8000/health || exit 1

# One worker: Lead Finder keeps jobs in memory and Bitrix rotates its refresh token.
CMD ["uvicorn", "ibex_api.main:app", "--host", "0.0.0.0", "--port", "8000", "--workers", "1"]
