# NEXUS Media — Render Free Private Cloud Test Deployment Checklist (M7.8.6)

> **Status:** Preparation package ONLY — **DO NOT deploy without explicit owner authorization** and independent verification.  
> **Scope:** Isolated, single-owner, API-only backend test container (local production workstation service, SQLite, media, and Tailscale remain completely untouched).

---

## 1. Pre-Publish Repository Hygiene (Before Any Git Push)

- Confirm **NO** secrets, `.env` files, `backend/storage/*.db*`, `backend/tmp_jobs/*`, or personal downloaded media are staged (`git status` + `.gitignore` + `.dockerignore`).
- Prefer a **private GitHub repository** (or private branch) if connecting Git to Render; never auto-publish a public repository without owner review.
- Never commit `NEXUS_MEDIA_ACCESS_TOKEN` to Git, `render.yaml`, or Dockerfile.

---

## 2. Render Web Service Configuration (Verified Against Render Docs 2026-11-22)

| Setting | Required Value |
|---|---|
| **Workspace Plan** | **Hobby** (`$0/month`, **no credit/debit card required**) |
| **Service Type** | **Web Service** |
| **Runtime** | **Docker** |
| **Dockerfile Path** | `deploy/cloud-test/Dockerfile` |
| **Docker Build Context** | `.` *(repository root)* |
| **Instance Type** | **Free** (`512 MB RAM`, `0.1 vCPU` shared, `750` free instance hours/month) |
| **Persistent Disk** | **None** *(not supported on Free tier; filesystem is ephemeral)* |
| **Health Check Path** | `/api/health` *(Render performs periodic HTTP `GET`; `2xx` = healthy)* |
| **Listening Port** | Dynamic `$PORT` (Render injects `PORT`, default `10000`) |

---

## 3. Required Secure Environment Variables (Render Dashboard)

Generate the private token locally (never log or commit):
```bash
openssl rand -hex 32
```

Set in Render Dashboard → **Environment** (all validated fail-closed by `deploy/cloud-test/entrypoint.sh` and Pydantic `Settings`):

| Variable | Value | Notes |
|---|---|---|
| `NEXUS_MEDIA_ACCESS_TOKEN` | `<64-hex random token>` | **Mark as Secret** (`32..256` ASCII chars, `>=10` distinct chars, no placeholders/whitespace) |
| `NEXUS_MEDIA_MAX_FILE_SIZE_BYTES` | `26214400` | `25 MiB` hard cap |
| `NEXUS_MEDIA_MAX_CONCURRENT_JOBS` | `1` | Strictly 1 worker |
| `NEXUS_MEDIA_MAX_QUEUED_JOBS` | `2` | Bounded queue depth (`0..4`) |
| `NEXUS_MEDIA_JOB_TTL_SECONDS` | `900` | `15 min` max retention |
| `NEXUS_MEDIA_MAX_TOTAL_STORAGE_BYTES` | `104857600` | `100 MiB` (`>= 2x max_file_size_bytes`) |
| `NEXUS_MEDIA_MAX_DURATION_SECONDS` | `600` | `10 min` max duration |
| `NEXUS_MEDIA_RATE_LIMIT_PER_MINUTE` | `20` | Authenticated media ops |
| `NEXUS_MEDIA_AUTH_RATE_LIMIT_PER_MINUTE` | `10` | Per-IP failed auth |
| `NEXUS_MEDIA_AUTH_GLOBAL_RATE_LIMIT_PER_MINUTE` | `15` | Global failed auth (oracle-free) |
| `NEXUS_MEDIA_UNAUTH_RATE_LIMIT_PER_MINUTE` | `30` | Per-IP unauth non-health cap |
| `NEXUS_MEDIA_UNAUTH_GLOBAL_RATE_LIMIT_PER_MINUTE` | `60` | Global unauth non-health cap |
| `NEXUS_MEDIA_RATE_LIMIT_MAX_KEYS` | `1024` | Bounded LRU memory |
| `NEXUS_MEDIA_SUBPROCESS_TIMEOUT_SECONDS` | `120` | Hard yt-dlp / FFmpeg timeout |
| `NEXUS_MEDIA_STORAGE_ROOT` | `/tmp/nexus_media/tmp_jobs` | Ephemeral non-root writable path |
| `NEXUS_MEDIA_DATABASE_PATH` | `/tmp/nexus_media/storage/nexus_media.db` | Ephemeral SQLite path |
| `NEXUS_MEDIA_TRUST_PROXY_HEADERS` | `false` | Blocks `X-Forwarded-For` spoofing |
| `NEXUS_MEDIA_DISABLE_API_DOCS` | `true` | Disables `/docs`, `/redoc`, `/openapi.json` |
| `NEXUS_MEDIA_DISABLE_VIDEO_TRANSCODING` | `true` | Blocks `libx264` (~447 MiB RSS OOM risk) |
| `NEXUS_MEDIA_DISABLE_NETWORK_FFPROBE` | `true` | Offline `ffprobe` only (`file,pipe`) |
| `NEXUS_MEDIA_ENFORCE_YTDLP_EGRESS_PROXY` | `true` | Routes `yt-dlp` through IP-pinning SSRF proxy |
| `NEXUS_MEDIA_DISABLE_YTDLP_GENERIC_EXTRACTOR` | `true` | Passes `--use-extractors default,-generic` |
| `NEXUS_MEDIA_DISABLE_DEV_CORS` | `true` | Disables localhost dev CORS origins |
| `NEXUS_MEDIA_ALLOW_LOOPBACK_FOR_TESTS` | `false` | Preserves strict loopback SSRF blocking |

---

## 4. Public URL, Workload, Storage & Resource Boundaries

- **Public URL Protection:** Render assigns a public HTTPS `*.onrender.com` URL. Every media/job/provider endpoint requires `NEXUS_MEDIA_ACCESS_TOKEN` (`X-Nexus-Token` header or `HttpOnly; SameSite=Strict; Secure` session cookie). Unauthenticated `GET/HEAD /api/health` exposes only `{"status":"ok","version":...,"auth_required":true,"authenticated":false}` and is decoupled from auth/unauth rate limiters so platform health checks stay reliable.
- **API-Only Container:** Frontend bundle is intentionally excluded (`GET /` returns `503 FRONTEND_NOT_BUILT`).
- **Allowed Media & Workload Policy:** Test **only** owner-owned or explicitly authorized public URLs, `<= 25 MiB`, `<= 10 min`, copy/remux MP4 or MP3 audio export. Never bypass DRM, login walls, CAPTCHA, or geo-restrictions.
- **Expected RAM / CPU / Disk:** Idle footprint `~51 MiB / 512 MiB` (`5 PIDs`). `0.1 vCPU` shared throttles CPU-heavy operations (`libx264` disabled). Temporary media and SQLite under `/tmp/nexus_media` are **ephemeral** — completely wiped on `15-minute` idle spin-down, restart, or redeploy (`~30–60 s` cold start on wake).

---

## 5. Usage, Billing Safeguards & Rollback / Deletion

- **Billing Safeguard:** Do **not** attach a payment card to the Render Hobby workspace during this test. Free Hobby limits verified against Render docs: `750` free instance hours/month, `5 GB/month` free outbound bandwidth (paid overages are `$0.15/GB` only if a payment method is attached; without a card, exceeding free workspace limits suspends the service instead of charging).
- **Immediate Rollback / Teardown:**
  1. Render Dashboard → Web Service → **Settings** → **Suspend Service** (immediate cutoff) or **Delete Web Service** (removes container, URL, and environment variables).
  2. Discard the temporary `NEXUS_MEDIA_ACCESS_TOKEN`.
  3. Confirm local workstation production remains untouched (`curl -sS http://127.0.0.1:8000/api/health`).
