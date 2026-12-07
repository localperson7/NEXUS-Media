# syntax=docker/dockerfile:1
# NEXUS Media — Hardened Isolated Cloud Test Backend Image (M7.8.6, Render Free Target)
# Base digest independently verified via `docker manifest inspect public.ecr.aws/docker/library/python:3.13-slim`
# Build from repository root:
#   docker build -f deploy/cloud-test/Dockerfile -t nexus-media-cloud-test:m7.8.6 .

FROM public.ecr.aws/docker/library/python:3.13-slim@sha256:e48f59cdba69a3cbd9ed2cf0f348d90d45a8d350d98134cf1070bc106ee9ed90

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    PORT=10000 \
    NEXUS_MEDIA_MAX_FILE_SIZE_BYTES=26214400 \
    NEXUS_MEDIA_MAX_CONCURRENT_JOBS=1 \
    NEXUS_MEDIA_MAX_QUEUED_JOBS=2 \
    NEXUS_MEDIA_JOB_TTL_SECONDS=900 \
    NEXUS_MEDIA_MAX_TOTAL_STORAGE_BYTES=104857600 \
    NEXUS_MEDIA_MAX_DURATION_SECONDS=600 \
    NEXUS_MEDIA_RATE_LIMIT_PER_MINUTE=20 \
    NEXUS_MEDIA_AUTH_RATE_LIMIT_PER_MINUTE=10 \
    NEXUS_MEDIA_AUTH_GLOBAL_RATE_LIMIT_PER_MINUTE=15 \
    NEXUS_MEDIA_UNAUTH_RATE_LIMIT_PER_MINUTE=30 \
    NEXUS_MEDIA_UNAUTH_GLOBAL_RATE_LIMIT_PER_MINUTE=60 \
    NEXUS_MEDIA_RATE_LIMIT_MAX_KEYS=1024 \
    NEXUS_MEDIA_SUBPROCESS_TIMEOUT_SECONDS=120 \
    NEXUS_MEDIA_STORAGE_ROOT=/tmp/nexus_media/tmp_jobs \
    NEXUS_MEDIA_DATABASE_PATH=/tmp/nexus_media/storage/nexus_media.db \
    NEXUS_MEDIA_ALLOW_LOOPBACK_FOR_TESTS=false \
    NEXUS_MEDIA_TRUST_PROXY_HEADERS=false \
    NEXUS_MEDIA_DISABLE_API_DOCS=true \
    NEXUS_MEDIA_DISABLE_VIDEO_TRANSCODING=true \
    NEXUS_MEDIA_DISABLE_NETWORK_FFPROBE=true \
    NEXUS_MEDIA_ENFORCE_YTDLP_EGRESS_PROXY=true \
    NEXUS_MEDIA_DISABLE_YTDLP_GENERIC_EXTRACTOR=true \
    NEXUS_MEDIA_DISABLE_DEV_CORS=true \
    TMPDIR=/tmp/nexus_media

# Install FFmpeg (includes ffprobe), CA certificates, and tini (PID-1 zombie reaper & signal forwarder)
RUN apt-get update \
    && apt-get install -y --no-install-recommends ffmpeg ca-certificates tini \
    && rm -rf /var/lib/apt/lists/*

# Create unprivileged runtime user (UID/GID 10001)
RUN groupadd --gid 10001 nexus \
    && useradd --uid 10001 --gid 10001 --no-create-home --shell /usr/sbin/nologin nexus

WORKDIR /app/backend

# Install pinned Python runtime dependencies
COPY deploy/cloud-test/requirements.lock.txt /tmp/requirements.lock.txt
RUN pip install --no-cache-dir -r /tmp/requirements.lock.txt \
    && rm -f /tmp/requirements.lock.txt

# Copy minimal backend application source and fail-closed entrypoint
COPY backend/app /app/backend/app
COPY deploy/cloud-test/entrypoint.sh /app/entrypoint.sh

# Prepare private ephemeral runtime directory owned by non-root user
RUN chmod 0555 /app/entrypoint.sh \
    && mkdir -p /tmp/nexus_media/tmp_jobs /tmp/nexus_media/storage \
    && chown -R 10001:10001 /tmp/nexus_media \
    && chmod 0700 /tmp/nexus_media

USER 10001:10001

EXPOSE 10000

HEALTHCHECK --interval=30s --timeout=5s --start-period=15s --retries=3 \
  CMD python -c "import os, urllib.request; port = os.environ.get('PORT', '10000'); r = urllib.request.urlopen(f'http://127.0.0.1:{port}/api/health', timeout=3); assert r.status == 200"

ENTRYPOINT ["/usr/bin/tini", "--", "/app/entrypoint.sh"]
