# NEXUS Media — M8 Migration Roadmap & Rollback Strategy

**Status:** Planning Complete (M8.0). **Awaiting explicit owner approval before M8.1 implementation.**  
**Prerequisite Gate:** Complete physical iPhone Safari/PWA acceptance of **M7.6** and ship **`v0.1.1-beta`** before starting cloud migration work so local self-hosted stability is locked in first.

---

## 1. Implementation Stages

### Prerequisite — M7.6C / `v0.1.1-beta` (Before Cloud Work)
- Owner verifies M7.6 iOS Safari & PWA download UX on a physical iPhone (small MP4, large MP4, JPG/PNG saved to Files/Photos).
- Commit `fix/m7-6-ios-download-tiktok-diag`, update `CHANGELOG.md`, merge into `main`, verify green GitHub Actions CI, and tag/release `v0.1.1-beta` (with owner approval).

---

### Stage M8.1 — Multi-User Session Isolation & Deployment Mode (`local` vs. `cloud_beta`)
**Goal:** Make the backend safe for multiple concurrent anonymous users without breaking local self-hosted mode.
- Add `NEXUS_MEDIA_DEPLOYMENT_MODE` (`local` default | `cloud_beta`) and `NEXUS_MEDIA_SESSION_SECRET`, `NEXUS_MEDIA_CORS_ORIGINS`, `NEXUS_MEDIA_TRUST_PROXY`.
- Add SQLite migration `v3`: `owner_session_id TEXT NOT NULL DEFAULT 'local-owner'` + index.
- Upgrade `job_id` to full 128-bit `uuid.uuid4().hex`.
- Implement signed anonymous session tokens + short-lived HMAC-signed download URLs (`exp <= 15 min`) for `cloud_beta` (solving Safari ITP third-party cookie restrictions cleanly).
- Scope `GET /api/jobs`, `GET /api/jobs/events`, `GET/HEAD /api/jobs/{id}/download`, `cancel`, `retry`, `delete` strictly to `owner_session_id`.
- Disable global `POST /api/jobs/cleanup` in `cloud_beta`.
- **Tests:** Cross-user isolation pytest suite (User A cannot list, stream SSE, download, cancel, or delete User B's jobs).

---

### Stage M8.2 — Resource Caps, Copy-Only Mode & Abuse Protection
**Goal:** Guarantee the backend survives inside Render Free (`512 MB RAM`, `0.1 vCPU`, `5 GB/mo` egress) and cannot be abused.
- Enforce `cloud_beta` profile defaults:
  - `max_file_size_bytes = 25 MB`
  - `max_duration_seconds = 600` (10 min)
  - `max_concurrent_jobs = 1` (queue limit `3`)
  - `max_global_storage_bytes = 150 MB`
  - `job_ttl_seconds = 900` (15 min), cleanup loop every `60 s`
  - `subprocess_timeout_seconds = 90`
- Disable server-side `libx264` video transcoding in `cloud_beta` (offer copy/remux MP4, MP3 `128–192 kbps` with `-threads 1`, and original images only; clearly label formats requiring transcoding as unavailable in Cloud Beta).
- Add pinned-IP `httpx` transport for direct media downloads to eliminate DNS rebinding TOCTOU.
- Upgrade `rate_limit.py` with trusted-proxy IP extraction, bounded memory pruning, per-session hourly/daily quotas, and a persistent/in-memory `120 MB/day` egress budget kill-switch (`503 DAILY_QUOTA_REACHED`).
- Integrate optional **Cloudflare Turnstile** verification (`NEXUS_MEDIA_TURNSTILE_SECRET`) on `/api/inspect` and `/api/jobs`.
- Mask `sig=` query parameters in Uvicorn access logs.
- **Tests:** OOM/resource-limit unit tests, Turnstile mock tests, daily egress kill-switch test, DNS-rebinding regression test, bounded rate-limiter memory test.

---

### Stage M8.3 — Containerization & Decoupled Frontend Build
**Goal:** Package backend cleanly for Docker and allow static frontend hosting on Cloudflare Pages.
- Add minimal production `backend/Dockerfile` (`python:3.13-slim`, `ffmpeg`, non-root user, `--workers 1`, binds `0.0.0.0:$PORT`).
- Support `VITE_API_BASE_URL` in `frontend/src/api.ts` and `frontend/src/hooks/useJobEvents.ts` (defaults to `""` for local single-origin mode).
- Update `frontend/public/sw.js` to bypass cross-origin API/download requests.
- Add Cloud Beta UI indicators: cold-start wake-up banner (`30–60 s`), visible `25 MB` / daily quota status, Turnstile widget when `health.turnstile_site_key` is present, and honest fallback copy pointing users to Self-Hosted NEXUS Media for large files/transcoding.
- Add Cloudflare Pages `_headers` (CSP, HSTS, `X-Content-Type-Options`, `Referrer-Policy`).
- **Tests:** Local Docker smoke test under strict `--memory=512m --cpus=0.25` container limits (`docker run --memory=512m`) proving zero OOMKills on images, 10–25 MB remux MP4, and MP3 exports!

---

### Stage M8.4 — Staging Verification & Limited Public Beta Launch (Requires Separate Owner Approval)
- Deploy static frontend to **Cloudflare Pages** (`$0`, no card).
- Deploy backend Docker image to **Render Free Web Service** (`$0`, no card, `NEXUS_MEDIA_DEPLOYMENT_MODE=cloud_beta`).
- Configure **Cloudflare Turnstile** (`$0`, no card) and strict `NEXUS_MEDIA_CORS_ORIGINS`.
- Verify live HTTPS end-to-end on Desktop, Android, and real iPhone Safari/PWA.
- Monitor Render dashboard bandwidth (`< 5 GB/mo`) and RAM (`< 350 MB` peak) for 7 days before linking from `NEXUS-Web`.

---

## 2. Rollback Strategy

Because `NEXUS_MEDIA_DEPLOYMENT_MODE=local` remains the default and all local behavior is preserved:

1. **Instant Cloud Kill-Switch (0 minutes):** Set `NEXUS_MEDIA_CLOUD_MAINTENANCE=true` or suspend the Render Free Web Service from the Render dashboard. No payment method exists, so cost remains strictly `$0`.
2. **Frontend Fallback:** Cloudflare Pages supports instant one-click rollback to any previous deployment, or switching to a maintenance/self-host-only landing banner.
3. **Zero Risk to Owner's Local Node:** Local `nexus-media.service`, Tailscale Serve, and local SQLite history are completely decoupled from cloud infrastructure and remain unaffected by any cloud failure or rollback.
4. **Git Isolation:** Each stage (`M8.1`–`M8.3`) is developed on isolated feature branches and must pass all local pytest + Vitest + Docker `512 MB` tests before merging to `main`.

---

## 3. Acceptance Criteria for Future Restricted Public Beta

A `$0` public beta deployment may only be declared ready when **all** criteria pass:

- [ ] **Cost Guarantee:** Zero credit cards or payment methods attached to Cloudflare, Render, or Turnstile; verified hard-suspension (no overage billing) on quota exhaustion.
- [ ] **Multi-User Isolation:** Automated tests prove two simultaneous sessions cannot see, stream, download, cancel, or delete each other's jobs.
- [ ] **512 MB Container Stability:** Local `512 MB RAM / 0.25 CPU` Docker test completes 10 consecutive jobs (image, 10–25 MB remux MP4, MP3) with peak RSS `< 320 MB` and zero OOMKills.
- [ ] **Abuse & Budget Controls:** Turnstile blocks unverified `POST /api/inspect` and `POST /api/jobs`; rate limiter isolates distinct `X-Forwarded-For` clients; exceeding `120 MB/day` cleanly returns `503 DAILY_QUOTA_REACHED`.
- [ ] **Security:** SSRF, redirect, DNS-rebinding pinned-IP, CORS allowlist, and log-masking tests all pass; no secrets in client bundle.
- [ ] **Real Device Acceptance:** Verified on Desktop, Android, and physical **iPhone Safari + PWA** (files visibly saved in Files/Photos).
- [ ] **Honest UX:** Cold start (`30–60 s`), `25 MB` file cap, copy-only MP4 restriction, and upstream platform limitations (TikTok/YouTube/Instagram datacenter blocks) are transparently communicated in the UI.

---

## 4. Decision Gate Sign-Off

**Engineering Recommendation:** **`LIMITED GO`**  
Proceed to **M7.6 physical iPhone acceptance → `v0.1.1-beta`** first, then await explicit owner authorization to begin **M8.1 (Multi-User Session Isolation)**.
