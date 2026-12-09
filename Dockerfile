# Golpoghor — production container image
# Includes FFmpeg/ffprobe for HLS transcoding and a single persistent data root
# for the SQLite accounts database plus uploaded media.
FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    USERS_DB_PATH=/app/data/users.db \
    MEDIA_DIR=/app/data/media \
    PORT=8000

# FFmpeg is required for HLS transcoding and embedded subtitle extraction.
RUN apt-get update \
    && apt-get install -y --no-install-recommends ffmpeg \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt

COPY app ./app
COPY static ./static
COPY templates ./templates

# One writable root for the mounted volume (accounts + uploads + HLS output).
RUN mkdir -p /app/data/media \
    && useradd --create-home --uid 10001 golpo \
    && chown -R golpo:golpo /app/data
USER golpo

EXPOSE 8000

# TCP readiness probe. (The app redirects HTTP to HTTPS when BASE_URL is https.)
HEALTHCHECK --interval=30s --timeout=5s --start-period=25s --retries=3 \
    CMD python -c "import os, socket; socket.create_connection(('127.0.0.1', int(os.getenv('PORT', '8000'))), 3).close()" || exit 1

# Rooms and accounts live in this process: keep exactly one worker/replica.
# --proxy-headers/--forwarded-allow-ips are needed behind host load balancers
# so HTTPS redirects and secure session cookies see the original scheme.
CMD ["sh", "-c", "exec uvicorn app.main:app --host 0.0.0.0 --port ${PORT:-8000} --workers 1 --proxy-headers --forwarded-allow-ips='*'"]
