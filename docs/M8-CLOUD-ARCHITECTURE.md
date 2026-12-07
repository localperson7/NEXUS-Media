# NEXUS Media — M8.0 Zero-Cost Cloud Architecture Design

**Target Budget:** Strictly **$0/month** (no credit card / payment method)  
**Target Mode:** **Restricted Public Beta / Demo** (while preserving 100% backward compatibility with the existing local self-hosted single-origin server)

---

## 1. Current Local Single-User Architecture (M7.6)

```mermaid
flowchart LR
    USER["Owner Devices\n(Desktop / iPhone Safari PWA)"] -->|HTTPS via Tailscale Serve\nPrivate Tailnet Only| API["FastAPI + Uvicorn\n(127.0.0.1:8000, systemd)"]
    API --> SPA["Static Frontend\n(frontend/dist)"]
    API --> AUTH["Optional Single Token\n(HMAC HttpOnly Cookie)"]
    API --> SEC["SSRF & Redirect Guard\n(security.py)"]
    API --> JM["In-Memory JobManager\n(Global dict + Semaphore=3 + SSE)"]
    JM <--> SQLITE["Local SQLite WAL\n(storage/nexus_media.db)"]
    JM --> PROC["yt-dlp + FFmpeg\n(500 MB / 60 min / full libx264)"]
    PROC --> DISK["Local POSIX tmp_jobs/\n(60 min TTL)"]
```

**Why this cannot simply be deployed publicly as-is:**
- Global job list & SSE broadcast expose all users' jobs to each other.
- `500 MB` file cap, `3` concurrent jobs, and unconstrained `libx264` transcoding exceed free-tier `512 MB RAM` and `5 GB/mo` egress immediately.
- Single shared `access_token` is unsuitable for anonymous public visitors.

---

## 2. Proposed Strictly-$0 Restricted Public Beta Architecture

```mermaid
flowchart TB
    CLIENT["Public Users\n(iOS Safari / Android / Desktop)"] -->|HTTPS · Unlimited Free Bandwidth| CFP["Cloudflare Pages\n(React + Vite PWA Static Frontend)\n$0 · No Card"]
    CLIENT -->|Turnstile Verification Token| TS["Cloudflare Turnstile\n(Anti-Bot Widget)\n$0 · No Card"]
    CLIENT -->|HTTPS API + Scoped SSE + File Download\nCredentials + Session Cookie| RENDER["Render Free Web Service (Docker)\nFastAPI + yt-dlp + FFmpeg\n0.1 vCPU · 512 MB RAM · 5 GB/mo Egress\n$0 · No Card · 15m Idle Sleep"]

    subgraph BACKEND ["Render Container (NEXUS_MEDIA_DEPLOYMENT_MODE=cloud_beta)"]
        SESS["Signed Anonymous Session Middleware\n(Per-browser owner_session_id)"]
        QUOTA["Quota & Budget Guard\n(Turnstile Verify + Proxy-Aware Rate Limit\n+ Daily Egress Cap 120 MB/day)"]
        SSRF["Hardened SSRF + Pinned-IP Guard\n(DNS Rebinding Protection)"]
        WORKER["Single-Slot Job Worker\n(Semaphore = 1 · Remux-Only MP4 / MP3 / Image\nMax 25 MB · Max 10 min · -threads 1)"]
        EPHEM["Ephemeral /tmp/nexus_jobs\n(Global Cap 150 MB · TTL 15 min\nAuto-cleanup every 60 s)"]
    end

    RENDER --> SESS --> QUOTA --> SSRF --> WORKER --> EPHEM
    WORKER -.->|Optional Phase 2 Metadata Persistence| TURSO["Turso Free (libSQL)\n5 GB · No Card\n(Optional — ephemeral SQLite sufficient for v1 Beta)"]
```

---

## 3. Component-by-Component Design

### 3.1 Static Frontend — Cloudflare Pages (`$0`, No Card, Unlimited Static Bandwidth)
- Hosts the compiled React/Vite PWA (`frontend/dist`) globally over HTTPS with **unlimited static egress**, so loading the UI, icons, fonts, and assets consumes **0 bytes** of Render's `5 GB/month` backend bandwidth!
- Reads `VITE_API_BASE_URL` (empty `""` in local single-origin mode; `https://<service>.onrender.com` in cloud beta mode).
- Displays an honest **Cloud Beta banner** when `health.deployment_mode === "cloud_beta"`:
  - Shows active limits (`<= 25 MB`, `<= 10 min`, copy-only MP4 / MP3 / original images, daily quota remaining).
  - Handles Render's `30–60 s` cold start gracefully with a `"Пробуждение облачного узла..."` indicator instead of an alarming offline error.
  - Keeps the iOS-compatible `Открыть и сохранить` (`?disposition=inline`) + manual fallback link UX from M7.6.

### 3.2 Backend API & Processing Worker — Render Free Docker Web Service (`$0`, No Card)
- Runs **one** lightweight Docker container (`python:3.13-slim` + static/apt `ffmpeg` + `yt-dlp` + FastAPI/Uvicorn with `--workers 1`).
- **Why combined API + single-slot in-process worker instead of Redis + Celery?**
  - Render Free does **not** allow separate Background Worker services (paid only), and free Redis has `25 MB` RAM with no persistence.
  - With `max_concurrent_jobs = 1` and `1` Uvicorn worker, an in-process `asyncio.Semaphore(1)` + ephemeral `/tmp` SQLite DB keeps RAM overhead minimal (`~90 MB` idle, `~155 MB` peak during remux/MP3), avoiding extra networked services and failure points.
- **Zero-overage guarantee:** Render Free without a payment method on file **suspends** the service if the `5 GB/month` egress cap is hit — it can **never** silently charge money. In addition, our own application-level `120 MB/day` egress counter pauses new downloads gracefully with a clear `503 DAILY_QUOTA_REACHED` message before Render's monthly cap is exhausted.

### 3.3 Multi-User Session & Job State Isolation
- Introduce an anonymous, HMAC-signed `owner_session_id` cookie (`nexus_media_sid`, 128-bit random ID + HMAC-SHA256 signature using server `NEXUS_MEDIA_SESSION_SECRET`).
- Every database row in `jobs` gains an indexed `owner_session_id TEXT NOT NULL` column (SQLite migration `v3`).
- `job_id` upgraded to full 128-bit `uuid.uuid4().hex` (32 hex chars).
- Every endpoint (`GET /api/jobs`, `GET /api/jobs/{id}`, `GET /api/jobs/events`, `POST /api/jobs/{id}/cancel`, `POST /api/jobs/{id}/retry`, `DELETE /api/jobs/{id}`, `GET /api/jobs/{id}/download`) strictly checks `record.owner_session_id == caller_session_id` (returning `404` on mismatch so job IDs cannot be enumerated across users).
- Global `POST /api/jobs/cleanup` is disabled in `cloud_beta` mode (replaced by automatic background TTL + disk-pressure reaper and per-session file deletion).

### 3.4 Temporary Storage & Download Delivery
- **Ephemeral `/tmp/nexus_jobs`** with `0700` permissions.
- **Strict global storage cap (`150 MB`)**: before starting a new job, if `used_bytes >= 150 MB`, run immediate cleanup of expired jobs; if still over cap, reject cleanly with `503 STORAGE_BUSY`.
- **Short TTL (`10–15 minutes`)** and cleanup loop every `60 seconds` (instead of `300 s`).
- **Streamed downloads** via FastAPI `FileResponse` with exact `Content-Type`, `Content-Length`, `Accept-Ranges: bytes`, `Content-Disposition` (`attachment` default, `inline` for iOS viewer), and an accounting wrapper that adds bytes served to the daily egress budget.
- **No external object storage (R2/S3):** Cloudflare R2 requires a credit card; serving directly from Render's ephemeral disk keeps the stack strictly cardless and simple while staying inside the `25 MB` file / `120 MB/day` budget.

### 3.5 Optional Metadata Persistence — Turso Free (`$0`, No Card)
- **Not required for M8.1–M8.2 Cloud Beta:** On a short-lived public demo where files expire in 15 minutes and sessions are anonymous, ephemeral container SQLite (recreated cleanly on cold start) is simpler, has zero network latency, and preserves user privacy (no long-term URL retention!).
- If persistent aggregate counters (e.g., monthly egress tracking surviving container restarts) are needed in M8.3, **Turso Free** (`5 GB`, no card, SQLite-compatible) can store **only** anonymized daily/monthly egress counters — never user URLs.

---

## 4. Local Mode vs. `$0` Cloud Beta Configuration Matrix

Both modes run from the **exact same codebase**, controlled solely by `NEXUS_MEDIA_DEPLOYMENT_MODE`:

| Parameter | Local Self-Hosted Mode (`local`, Default) | `$0` Cloud Beta Mode (`cloud_beta`) |
| :--- | :--- | :--- |
| **Max File Size** | `500 MB` | **`25 MB`** |
| **Max Duration** | `60 min` | **`10 min`** |
| **Max Concurrent Jobs** | `3` | **`1`** (queue depth cap: `3`) |
| **FFmpeg Video Transcode (`libx264`)** | Enabled | **Disabled (Remux / Stream-Copy MP4 only)** |
| **FFmpeg Audio Export (`MP3`)** | Enabled (`128–320 kbps`) | Enabled (`128–192 kbps`, `-threads 1`) |
| **Original Images (Pillow)** | Enabled | Enabled (`<= 25 MB`) |
| **Temp File TTL** | `60 min` | **`15 min`** |
| **Global Temp Disk Cap** | Unbounded (local disk) | **`150 MB`** |
| **Daily Egress Budget** | Unlimited (local network) | **`120 MB/day`** (`~3.6 GB/mo` < Render `5 GB/mo`) |
| **Per-Session Quota** | Unlimited | **`5` jobs/hour, `10` jobs/day** |
| **Anti-Bot Verification** | None (private tailnet) | **Cloudflare Turnstile** on `/api/inspect` & `/api/jobs` |
| **Availability / Cold Starts** | Always-on while PC is running | **Sleeps after 15 min idle (~30–60 s cold start); no 24/7 SLA** |
| **User Isolation** | Single owner (+ optional token) | **Strict per-browser signed anonymous session** |
| **Monthly Cost** | `$0` (owner hardware) | **`$0` (no payment method; hard-capped)** |

---

## 5. Honest Operational Limitations of the `$0` Architecture

1. **Not 24/7 Instant:** Render Free spins down after 15 minutes of inactivity; the first user after idle waits `30–60 s` for container startup.
2. **Not for Large Videos or Transcoding:** Files `> 25 MB` and non-H.264 streams requiring `libx264` re-encoding are explicitly rejected in `cloud_beta` with a clear message directing users to self-hosted NEXUS Media.
3. **Strict Public Volume Ceiling:** At `120 MB/day` (`~3.6 GB/month`), the beta supports roughly `10–60` small downloads per day across all public visitors. Once reached, the API pauses new jobs until the next UTC day (never incurring charges).
4. **Cross-Origin Cookie Caveat on iOS Safari (ITP):** If the frontend is hosted on `*.pages.dev` and the backend on `*.onrender.com`, Safari's Intelligent Tracking Prevention (ITP) blocks third-party `SameSite=None` cookies!
   - **Solution (zero cost, no domain purchase required):** In `cloud_beta` mode, issue a signed `X-Nexus-Session` bearer token stored in `sessionStorage` for `fetch()` calls, plus short-lived HMAC-signed download URLs (`?sig=...&exp=...`, valid for 15 minutes, bound to `job_id` + `owner_session_id`) for `<a href>` / iOS Safari inline opening and `EventSource` SSE — avoiding third-party cookie rejection completely without buying a custom domain!
   - *(Note: On local single-origin mode, existing `HttpOnly; SameSite=Strict` cookies remain completely untouched.)*
