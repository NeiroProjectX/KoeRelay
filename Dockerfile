FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    KOERELAY_CONFIG=/app/config.yaml

WORKDIR /app

COPY requirements.txt ./requirements.txt
RUN pip install --no-cache-dir --prefer-binary -r requirements.txt

COPY koerelay ./koerelay
COPY scripts ./scripts

RUN groupadd --system --gid 1000 koerelay \
    && useradd --system --uid 1000 --gid 1000 --no-create-home koerelay \
    && mkdir -p /app/data/sessions /app/data/covers /app/data/stream_cache \
    && chown -R 1000:1000 /app/data

USER koerelay

EXPOSE 8888

HEALTHCHECK --interval=30s --timeout=5s --start-period=20s --retries=3 \
    CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8888/api/health', timeout=3)" || exit 1

CMD ["python", "-m", "koerelay.main", "--config", "/app/config.yaml"]
