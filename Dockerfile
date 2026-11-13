FROM python:3.11-slim

WORKDIR /app

RUN apt-get update && apt-get install -y --no-install-recommends \
    curl \
    libatomic1 \
    && rm -rf /var/lib/apt/lists/*

COPY requirements.txt /app/requirements.txt
RUN pip install --no-cache-dir -r /app/requirements.txt

# Chromium + OS deps for the Playwright/Crawl4AI scraping tiers.
RUN playwright install --with-deps chromium

# DuckDB's S3 reader (Overture Maps discovery) and Iceberg reader (Foursquare
# discovery), installed now so a running task never has to download them.
RUN python -c "import duckdb; c = duckdb.connect(); [c.execute(f'INSTALL {e}') for e in ('httpfs', 'avro', 'iceberg')]"

# Backend runtime only. The Streamlit UI, tests, local files and Git metadata
# are intentionally absent from this image.
COPY backend /app/backend
COPY agents /app/agents
COPY config /app/config
COPY llm /app/llm
COPY orchestration /app/orchestration
COPY prompts /app/prompts
COPY tools /app/tools
COPY lead_quality.py schemas.py lead_hub.py usage.py jobs.py /app/

EXPOSE 8000

CMD ["uvicorn", "backend.main:app", "--host", "0.0.0.0", "--port", "8000"]
