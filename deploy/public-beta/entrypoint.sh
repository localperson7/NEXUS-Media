#!/bin/sh
set -eu

# Fail-closed safety checks for public-beta deployment
case "${NEXUS_MEDIA_ALLOW_LOOPBACK_FOR_TESTS:-false}" in
  ""|false|0|no) ;;
  *)
    echo "FATAL: NEXUS_MEDIA_ALLOW_LOOPBACK_FOR_TESTS must be false in public-beta mode." >&2
    exit 1
    ;;
esac

MAX_JOBS="${NEXUS_MEDIA_MAX_CONCURRENT_JOBS:-1}"
if [ "$MAX_JOBS" -gt 1 ] 2>/dev/null; then
  echo "FATAL: NEXUS_MEDIA_MAX_CONCURRENT_JOBS=$MAX_JOBS exceeds free-tier limit (1)." >&2
  exit 1
fi

MAX_BYTES="${NEXUS_MEDIA_MAX_FILE_SIZE_BYTES:-26214400}"
if [ "$MAX_BYTES" -gt 26214400 ] 2>/dev/null; then
  echo "FATAL: NEXUS_MEDIA_MAX_FILE_SIZE_BYTES=$MAX_BYTES exceeds 25 MB limit (26214400)." >&2
  exit 1
fi

mkdir -p "${NEXUS_MEDIA_STORAGE_ROOT:-/tmp/nexus_media/tmp_jobs}" "$(dirname "${NEXUS_MEDIA_DATABASE_PATH:-/tmp/nexus_media/storage/nexus_media.db}")"
chmod 0700 /tmp/nexus_media 2>/dev/null || true

exec uvicorn app.main:app \
  --host 0.0.0.0 \
  --port "${PORT:-10000}" \
  --workers 1 \
  --no-server-header \
  --timeout-graceful-shutdown 10
