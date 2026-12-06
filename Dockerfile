FROM python:3.12-slim
WORKDIR /app
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
RUN apt-get update \
    && apt-get install -y --no-install-recommends ffmpeg default-mysql-client \
    && rm -rf /var/lib/apt/lists/*
COPY requirements.txt requirements-mcp.txt ./
RUN pip install --no-cache-dir -r requirements.txt -r requirements-mcp.txt
COPY app ./app
COPY scripts ./scripts
# Database and tables MUST be manually initialized before this service starts.
CMD ["python", "-m", "scripts.run_services"]
