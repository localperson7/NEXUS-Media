#!/bin/sh
set -eu

# Strict fail-closed security gate for isolated cloud test deployments (M7.8.4-FIX).
# Never logs NEXUS_MEDIA_ACCESS_TOKEN and rejects empty, zero, negative, leading-zero,
# integer-overflow, non-numeric, weak-token, or out-of-range configuration before starting Uvicorn.

require_strict_uint() {
  VAR_NAME="$1"
  VAR_VAL="$2"
  MIN_VAL="$3"
  MAX_VAL="$4"

  if [ -z "$VAR_VAL" ]; then
    echo "FATAL: ${VAR_NAME} must be set and non-empty." >&2
    exit 1
  fi
  case "$VAR_VAL" in
    *[!0-9]*)
      echo "FATAL: ${VAR_NAME} must be a strict non-negative integer (no signs, decimals, or whitespace)." >&2
      exit 1
      ;;
    0?*)
      echo "FATAL: ${VAR_NAME} must not contain leading zeros." >&2
      exit 1
      ;;
  esac
  # Cap digit length <= 9 (max 999,999,999 < 2^31-1) BEFORE numeric comparison to prevent
  # POSIX sh / dash 64-bit integer overflow bypasses (where `[` returns exit code 2).
  if [ "${#VAR_VAL}" -gt 9 ]; then
    echo "FATAL: ${VAR_NAME} exceeds maximum allowed integer length (${VAR_VAL})." >&2
    exit 1
  fi
  if [ "$VAR_VAL" -lt "$MIN_VAL" ] || [ "$VAR_VAL" -gt "$MAX_VAL" ]; then
    echo "FATAL: ${VAR_NAME} must be between ${MIN_VAL} and ${MAX_VAL} (got ${VAR_VAL})." >&2
    exit 1
  fi
}

require_bool_exact() {
  VAR_NAME="$1"
  VAR_VAL="$2"
  EXPECTED="$3"
  NORM=$(printf '%s' "$VAR_VAL" | tr '[:upper:]' '[:lower:]')
  if [ "$EXPECTED" = "true" ]; then
    case "$NORM" in
      true|1) return 0 ;;
      *)
        echo "FATAL: ${VAR_NAME} must be true/1 in cloud test mode." >&2
        exit 1
        ;;
    esac
  else
    case "$NORM" in
      false|0) return 0 ;;
      *)
        echo "FATAL: ${VAR_NAME} must be false/0 in cloud test mode." >&2
        exit 1
        ;;
    esac
  fi
}

# 1. Mandatory strong random access token (never logged)
TOKEN="${NEXUS_MEDIA_ACCESS_TOKEN-}"
if [ -z "$TOKEN" ]; then
  echo "FATAL: NEXUS_MEDIA_ACCESS_TOKEN must be set for cloud test mode." >&2
  exit 1
fi

# Allow only printable non-whitespace ASCII token characters (blocks spaces, tabs, CR, LF, multi-byte UTF-8 tricks)
case "$TOKEN" in
  *[!A-Za-z0-9._~+/=-]*)
    echo "FATAL: NEXUS_MEDIA_ACCESS_TOKEN contains whitespace, control, or non-ASCII characters. Generate with: openssl rand -hex 32" >&2
    exit 1
    ;;
esac

TOKEN_LEN="${#TOKEN}"
if [ "$TOKEN_LEN" -lt 32 ] || [ "$TOKEN_LEN" -gt 256 ]; then
  echo "FATAL: NEXUS_MEDIA_ACCESS_TOKEN must be between 32 and 256 ASCII characters long." >&2
  exit 1
fi

TOKEN_LOWER=$(printf '%s' "$TOKEN" | tr '[:upper:]' '[:lower:]')
case "$TOKEN_LOWER" in
  *change_me*|*changeme*|*replace*|*example*|*placeholder*|*test-token*|*test_token*|*secret*|*password*|*default*|*dummy*|*sample*)
    echo "FATAL: NEXUS_MEDIA_ACCESS_TOKEN looks like a placeholder value. Generate with: openssl rand -hex 32" >&2
    exit 1
    ;;
esac

# Minimum character diversity check (rejects trivial repeated patterns like 'aaaa...' or '0101...')
UNIQUE_CHARS=$(printf '%s' "$TOKEN" | fold -w1 | sort -u | wc -l | tr -d ' ')
if [ "$UNIQUE_CHARS" -lt 10 ]; then
  echo "FATAL: NEXUS_MEDIA_ACCESS_TOKEN has insufficient entropy (<10 distinct characters). Generate with: openssl rand -hex 32" >&2
  exit 1
fi

# 2. Strict boolean security invariants (reject explicit empty overrides too via ${VAR-default})
ALLOW_LOOPBACK="${NEXUS_MEDIA_ALLOW_LOOPBACK_FOR_TESTS-false}"
require_bool_exact "NEXUS_MEDIA_ALLOW_LOOPBACK_FOR_TESTS" "$ALLOW_LOOPBACK" "false"

TRUST_PROXY="${NEXUS_MEDIA_TRUST_PROXY_HEADERS-false}"
require_bool_exact "NEXUS_MEDIA_TRUST_PROXY_HEADERS" "$TRUST_PROXY" "false"

DISABLE_DOCS="${NEXUS_MEDIA_DISABLE_API_DOCS-true}"
require_bool_exact "NEXUS_MEDIA_DISABLE_API_DOCS" "$DISABLE_DOCS" "true"

DISABLE_TRANSCODE="${NEXUS_MEDIA_DISABLE_VIDEO_TRANSCODING-true}"
require_bool_exact "NEXUS_MEDIA_DISABLE_VIDEO_TRANSCODING" "$DISABLE_TRANSCODE" "true"

DISABLE_NET_FFPROBE="${NEXUS_MEDIA_DISABLE_NETWORK_FFPROBE-true}"
require_bool_exact "NEXUS_MEDIA_DISABLE_NETWORK_FFPROBE" "$DISABLE_NET_FFPROBE" "true"

ENFORCE_YTDLP_PROXY="${NEXUS_MEDIA_ENFORCE_YTDLP_EGRESS_PROXY-true}"
require_bool_exact "NEXUS_MEDIA_ENFORCE_YTDLP_EGRESS_PROXY" "$ENFORCE_YTDLP_PROXY" "true"

DISABLE_GENERIC_IE="${NEXUS_MEDIA_DISABLE_YTDLP_GENERIC_EXTRACTOR-true}"
require_bool_exact "NEXUS_MEDIA_DISABLE_YTDLP_GENERIC_EXTRACTOR" "$DISABLE_GENERIC_IE" "true"

DISABLE_DEV_CORS="${NEXUS_MEDIA_DISABLE_DEV_CORS-true}"
require_bool_exact "NEXUS_MEDIA_DISABLE_DEV_CORS" "$DISABLE_DEV_CORS" "true"

# 3. Strict integer & range bounds for ALL security-sensitive variables
MAX_JOBS="${NEXUS_MEDIA_MAX_CONCURRENT_JOBS-1}"
require_strict_uint "NEXUS_MEDIA_MAX_CONCURRENT_JOBS" "$MAX_JOBS" 1 1

MAX_QUEUED="${NEXUS_MEDIA_MAX_QUEUED_JOBS-2}"
require_strict_uint "NEXUS_MEDIA_MAX_QUEUED_JOBS" "$MAX_QUEUED" 0 4

MAX_BYTES="${NEXUS_MEDIA_MAX_FILE_SIZE_BYTES-26214400}"
require_strict_uint "NEXUS_MEDIA_MAX_FILE_SIZE_BYTES" "$MAX_BYTES" 1 26214400

JOB_TTL="${NEXUS_MEDIA_JOB_TTL_SECONDS-900}"
require_strict_uint "NEXUS_MEDIA_JOB_TTL_SECONDS" "$JOB_TTL" 60 900

MAX_TOTAL_STORAGE="${NEXUS_MEDIA_MAX_TOTAL_STORAGE_BYTES-104857600}"
require_strict_uint "NEXUS_MEDIA_MAX_TOTAL_STORAGE_BYTES" "$MAX_TOTAL_STORAGE" 52428800 134217728
if [ "$MAX_TOTAL_STORAGE" -lt $((MAX_BYTES * 2)) ]; then
  echo "FATAL: NEXUS_MEDIA_MAX_TOTAL_STORAGE_BYTES must be at least 2x NEXUS_MEDIA_MAX_FILE_SIZE_BYTES." >&2
  exit 1
fi

MAX_DURATION="${NEXUS_MEDIA_MAX_DURATION_SECONDS-600}"
require_strict_uint "NEXUS_MEDIA_MAX_DURATION_SECONDS" "$MAX_DURATION" 10 900

RATE_LIMIT="${NEXUS_MEDIA_RATE_LIMIT_PER_MINUTE-20}"
require_strict_uint "NEXUS_MEDIA_RATE_LIMIT_PER_MINUTE" "$RATE_LIMIT" 1 60

AUTH_RATE_LIMIT="${NEXUS_MEDIA_AUTH_RATE_LIMIT_PER_MINUTE-10}"
require_strict_uint "NEXUS_MEDIA_AUTH_RATE_LIMIT_PER_MINUTE" "$AUTH_RATE_LIMIT" 1 20

AUTH_GLOBAL_RATE_LIMIT="${NEXUS_MEDIA_AUTH_GLOBAL_RATE_LIMIT_PER_MINUTE-15}"
require_strict_uint "NEXUS_MEDIA_AUTH_GLOBAL_RATE_LIMIT_PER_MINUTE" "$AUTH_GLOBAL_RATE_LIMIT" 1 30
if [ "$AUTH_GLOBAL_RATE_LIMIT" -lt "$AUTH_RATE_LIMIT" ]; then
  echo "FATAL: NEXUS_MEDIA_AUTH_GLOBAL_RATE_LIMIT_PER_MINUTE must be >= NEXUS_MEDIA_AUTH_RATE_LIMIT_PER_MINUTE." >&2
  exit 1
fi

UNAUTH_RATE_LIMIT="${NEXUS_MEDIA_UNAUTH_RATE_LIMIT_PER_MINUTE-30}"
require_strict_uint "NEXUS_MEDIA_UNAUTH_RATE_LIMIT_PER_MINUTE" "$UNAUTH_RATE_LIMIT" 1 60

UNAUTH_GLOBAL_RATE_LIMIT="${NEXUS_MEDIA_UNAUTH_GLOBAL_RATE_LIMIT_PER_MINUTE-60}"
require_strict_uint "NEXUS_MEDIA_UNAUTH_GLOBAL_RATE_LIMIT_PER_MINUTE" "$UNAUTH_GLOBAL_RATE_LIMIT" 1 120
if [ "$UNAUTH_GLOBAL_RATE_LIMIT" -lt "$UNAUTH_RATE_LIMIT" ]; then
  echo "FATAL: NEXUS_MEDIA_UNAUTH_GLOBAL_RATE_LIMIT_PER_MINUTE must be >= NEXUS_MEDIA_UNAUTH_RATE_LIMIT_PER_MINUTE." >&2
  exit 1
fi

RATE_LIMIT_MAX_KEYS="${NEXUS_MEDIA_RATE_LIMIT_MAX_KEYS-1024}"
require_strict_uint "NEXUS_MEDIA_RATE_LIMIT_MAX_KEYS" "$RATE_LIMIT_MAX_KEYS" 64 4096

SUBPROCESS_TIMEOUT="${NEXUS_MEDIA_SUBPROCESS_TIMEOUT_SECONDS-120}"
require_strict_uint "NEXUS_MEDIA_SUBPROCESS_TIMEOUT_SECONDS" "$SUBPROCESS_TIMEOUT" 15 180

LISTEN_PORT="${PORT-10000}"
require_strict_uint "PORT" "$LISTEN_PORT" 1 65535

# 4. Private ephemeral runtime directories
STORAGE_ROOT="${NEXUS_MEDIA_STORAGE_ROOT-/tmp/nexus_media/tmp_jobs}"
DB_PATH="${NEXUS_MEDIA_DATABASE_PATH-/tmp/nexus_media/storage/nexus_media.db}"
if [ -z "$STORAGE_ROOT" ] || [ -z "$DB_PATH" ]; then
  echo "FATAL: Storage and database paths must be non-empty." >&2
  exit 1
fi
mkdir -p "$STORAGE_ROOT"
mkdir -p "$(dirname "$DB_PATH")"
chmod 700 /tmp/nexus_media 2>/dev/null || true

echo "Starting NEXUS Media Cloud Test Server on 0.0.0.0:${LISTEN_PORT} (auth=mandatory, docs=disabled, transcode=disabled, ytdlp_proxy=enforced, max_jobs=${MAX_JOBS}, max_queued=${MAX_QUEUED}, max_bytes=${MAX_BYTES}, ttl=${JOB_TTL}s, storage_budget=${MAX_TOTAL_STORAGE}B)"

# NOTE: Do NOT pass --proxy-headers --forwarded-allow-ips="*" so attackers cannot
# spoof leftmost X-Forwarded-For values to bypass rate limiting.
# HTTPS Secure cookie detection continues to work behind Render via X-Forwarded-Proto in app/auth.py.
exec python -m uvicorn app.main:app \
  --host 0.0.0.0 \
  --port "${LISTEN_PORT}" \
  --workers 1
