FROM python:3.12-slim-bookworm
WORKDIR /app
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
RUN apt-get update \
    && apt-get install -y --no-install-recommends ffmpeg libjxl-tools \
    && rm -rf /var/lib/apt/lists/*
COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt "httpx[socks]>=0.28,<1" "requests[socks]>=2,<3"
COPY app ./app
COPY scripts/check_v10_config.py scripts/check_ugoira_conversion.py ./scripts/
# No SQL initialization, V9 supervisor, MCP server or migration automation.
CMD ["uvicorn", "app.v10_boot:create_production_app", "--factory", "--host", "0.0.0.0", "--port", "8000", "--workers", "1", "--no-access-log"]
