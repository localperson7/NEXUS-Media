# NEXUS Media — M8.0 Zero-Cost Cloud Feasibility Audit

**Date of verification:** 2026-11-22  
**Project state:** `v0.1.0-beta` (public release), active local branch `fix/m7-6-ios-download-tiktok-diag` (M7.6B locally activated; **physical iPhone Safari/PWA acceptance still pending**)  
**Budget constraint:** **Strictly $0** — no purchases, subscriptions, paid trials, or credit cards / payment methods on file.  
**Decision Gate Verdict:** **`LIMITED GO`** *(a strictly bounded $0 Public Beta / Demo is technically feasible; a full-featured, 24/7, 100 MB+ transcoding public media service is **NOT** feasible at $0 without a payment method).*

---

## 1. Phase A — Current Local Architecture Audit

Inspection of the current repository (`/home/abdu/Projects/NEXUS-Media`) confirms the application was engineered for a **single-owner, persistent local workstation** (`127.0.0.1:8000` behind private Tailscale Serve). It is **not** ready for public multi-user cloud hosting as-is.

| Subsystem | Current Implementation (Verified in Code) | Why It Fails in a Public Multi-User Cloud |
| :--- | :--- | :--- |
| **Job Ownership & Multi-Tenancy** | `backend/app/jobs.py` (`JobManager.list_jobs`, `subscribe`, `get_job`, `delete_job_record`), `backend/app/database.py` (`jobs` table has no `owner_id` / `session_id`), `backend/app/main.py` (`GET /api/jobs`, `POST /api/jobs/cleanup`). | **Critical blocker:** Every user sees every other user's URLs, titles, thumbnails, and SSE events, and can download, cancel, retry, or wipe all files globally. `job_id` is only 48 bits (`uuid4().hex[:12]`). |
| **Authentication Model** | `backend/app/auth.py`: optional single shared `NEXUS_MEDIA_ACCESS_TOKEN` with `HttpOnly; SameSite=Strict` cookie. | Built for 1 owner, not anonymous public visitors. Public deployment needs per-visitor signed anonymous session cookies to scope jobs without requiring accounts. |
| **In-Memory State & Queues** | `JobManager._jobs`, `_semaphore`, `_subscribers`, `_event_history`, `asyncio.create_task` (`jobs.py`), `SlidingWindowRateLimiter._hits` (`rate_limit.py`). | Single-process only. Any horizontal scaling or multi-worker Uvicorn setup breaks job lookup, SSE delivery, concurrency caps, and rate limiting. `_hits` dictionary grows unbounded under bot IP rotation. |
| **Client IP Rate Limiting** | `backend/app/rate_limit.py`: reads `request.client.host`. | Behind any cloud reverse proxy (Render, Cloudflare), `request.client.host` is the **proxy IP**, causing all public users to share one rate-limit bucket. |
| **Local Disk & Ephemeral Storage** | `backend/app/config.py`: `storage_root = backend/tmp_jobs`, `database_path = backend/storage/nexus_media.db`. `media_processor.py` stores both `source_stream.*` and `final_mp4` simultaneously (`~2×` file size peak disk). | Free cloud containers have ephemeral filesystems wiped on sleep/restart. No global disk quota exists across jobs (current `500 MB` × `3` concurrent + completed files can easily exceed `2–5 GB` and crash a small container). |
| **FFmpeg CPU & RAM Profile** | `backend/app/media_processor.py`: `ffmpeg -c:v libx264 -preset veryfast` with **no `-threads` cap**. | Local measurement shows `libx264` peaks at **371–422 MB RSS** on a 10 MB 720p clip — triggering immediate OOMKill on 512 MB free cloud containers. |
| **CORS & Single-Origin Assumption** | `backend/app/main.py`: hardcoded `allow_origins` for `127.0.0.1:5173/4173`; serves `frontend/dist` directly. | Splitting static frontend (Cloudflare Pages / GitHub Pages) from a separate backend API requires explicit configurable CORS origins, `SameSite=None; Secure` (or same-domain proxy) cookie handling, and `credentials: 'include'`. |
| **Service Worker Caching** | `frontend/public/sw.js` (`nexus-media-shell-v3`): assumes `/api/*` lives on `self.location.origin`. | If frontend and backend are on different domains, cross-origin API/download URLs must be configured via `VITE_API_BASE_URL` and excluded from SW interception. |
| **Network Connectivity to Providers** | Host ISP currently times out TLS handshakes to `vt.tiktok.com` and `www.tiktok.com` (`504 SOURCE_NETWORK_TIMEOUT`). | Moving to cloud hosting does **not** automatically solve provider availability: cloud datacenter ASNs (AWS, GCP, Render, Oracle) are aggressively rate-limited or bot-challenged by YouTube (`Sign in to confirm you're not a bot`), Instagram (login walls), and TikTok. |

---

## 2. Phase B — Truly Free ($0, No Payment Method) Hosting Research

All provider specifications below were verified against current official documentation on **2026-11-22**. Temporary trials, expiring credits, and tiers that require a credit/debit card on file are explicitly flagged and disqualified under the strict `$0 / no payment method` rule.

### 2.1 Candidate Hosting Comparison Matrix

| Provider / Tier | Ongoing $0? | Credit Card Required? | Sleeps When Idle? | Python FastAPI + FFmpeg + yt-dlp? | CPU / RAM / Execution Limits | Persistent Storage | Monthly Egress Limit & Overage Policy | Public HTTPS | Suitability Under Strict $0 Rule |
| :--- | :---: | :---: | :---: | :---: | :--- | :--- | :--- | :---: | :--- |
| **Cloudflare Pages (Free)** | **Yes** | **No** | No | **No** (static + 10 ms CPU Workers only) | Static CDN (500 builds/mo, 20k files) | None (static assets) | **Unlimited** static bandwidth (no overage bills) | Yes (`*.pages.dev`) | **BEST for Static Frontend** |
| **GitHub Pages (Free)** | **Yes** | **No** | No | **No** (static only) | 1 GB published site size | None (static assets) | **100 GB/mo** soft limit (non-commercial / project sites) | Yes (`*.github.io`) | **Good Frontend Alternative** |
| **Render Free Web Service** | **Yes** (750 hrs/mo) | **No** | **Yes** (after 15 min; ~30–60 s cold start) | **Yes** (custom `Dockerfile` with Python, FFmpeg, yt-dlp) | **~0.1 vCPU, 512 MB RAM**; random restarts; no paid BG worker | **None** (ephemeral disk only; free Postgres expires after 30 days) | **5 GB/mo** outbound across Hobby workspace; **suspended if exceeded without card** (no silent bills) | Yes (`*.onrender.com`) | **ONLY viable $0 no-card Docker/FFmpeg backend** — strictly for small-file, copy-only beta |
| **Turso (Free)** | **Yes** | **No** | No | DB only (libSQL / SQLite-compatible) | Metadata DB only | **5 GB** storage, 500M reads / 10M writes per mo | Soft/hard cap (no card) | Yes (TLS) | **Optional** cardless metadata store (if history persistence is desired) |
| **Neon (Free)** | **Yes** | **No** | Yes (5 min scale-to-zero) | DB only (Serverless Postgres) | 100 CU-hrs/mo | **1 GB** storage | 5 GB/mo | Yes (TLS) | Optional metadata DB alternative |
| **Supabase (Free)** | **Yes** | **No** | Pauses after 7 days idle | DB + 1 GB file storage only | Shared Nano | 500 MB DB + 1 GB Storage | 5 GB/mo | Yes | Optional, but 7-day hard pause is inconvenient |
| **Vercel (Hobby Free)** | **Yes** | **No** | Serverless | Partial (Python + Fluid Compute up to 300 s, 500 MB bundle cap) | **4.5 MB** non-streamed payload cap; no long-lived SSE / local disk state | None | 100 GB Fast Data Transfer (hobby non-commercial) | Yes | **Poor fit** for async `yt-dlp`/FFmpeg + SSE + file downloads |
| **Cloudflare Workers (Free)** | **Yes** | **No** | No | **No** (V8 isolate, 10 ms CPU/req, no POSIX binaries) | 100k req/day, 10 ms CPU | KV/D1 tiny limits | Included | Yes | **Not viable** for FFmpeg/`yt-dlp` |
| **Cloudflare R2 (Free Tier)** | 10 GB free | **YES (card required)** | No | Object storage only | N/A | 10 GB free | Zero egress fee | Yes | **DISQUALIFIED** (requires credit card on file) |
| **Hugging Face Spaces (`cpu-basic` Docker)** | **No** (custom Docker requires PRO `$9/mo` in 2025/2026) | **YES (HTTP 402 without paid plan)** | Yes (up to 48 h idle) | Paid only for Docker | 2 vCPU / 16 GB RAM (PRO only) | 50 GB ephemeral | Included in PRO | Yes | **DISQUALIFIED** under $0 rule (only Static & limited Gradio ZeroGPU are free) |
| **Oracle Cloud Always Free** | Yes (Ampere A1 / E2 Micro) | **YES (mandatory card verification)** | No | Yes | Up to 4 OCPU / 24 GB RAM ARM | 200 GB block volume | 10 TB/mo | Yes | **DISQUALIFIED** (strictly requires credit/debit card) |
| **Google Cloud Run Always Free** | Monthly free quota | **YES (Cloud Billing account + card required)** | Scales to zero | Yes (Docker) | 180k vCPU-s, 360k GiB-s/mo | Ephemeral only | 1 GiB/mo North America egress (overages billed!) | Yes | **DISQUALIFIED** (requires billing card + overage risk) |
| **Koyeb (Free)** | 1 small service | **YES (card + auth hold required)** | Yes (1 h idle) | Yes (Docker) | 0.1 vCPU, 512 MB RAM, 2 GB disk | Ephemeral | Fair use | Yes (`*.koyeb.app`) | **DISQUALIFIED** (requires credit card) |
| **Fly.io** | **No** (permanent free tier removed; 7-day $1 trial then card) | **YES** | Auto-stop | Yes | Pay-as-you-go (<$5 waiver requires card) | Paid volumes | Metered | Yes | **DISQUALIFIED** (requires credit card) |
| **Railway (Free Plan)** | $1/mo credit after 30-day $5 trial | No for Free plan | Yes | Yes (Docker) | Metered per second; **$0.05/GB egress** | Ephemeral | $1/mo covers ~20 GB egress *with zero CPU/RAM*, or a few hours of media processing | Yes | **Not sustainable** for media workloads (exhausts $1 credit rapidly) |

### 2.2 Official Documentation References (Verified 2026-11-22)

- **Cloudflare Pages Limits & Pricing:** https://developers.cloudflare.com/pages/platform/limits/
- **Cloudflare Workers Pricing & CPU Limits (10 ms Free):** https://developers.cloudflare.com/workers/platform/limits/
- **Cloudflare R2 Pricing & Billing Requirement:** https://developers.cloudflare.com/r2/pricing/
- **GitHub Pages Usage Limits (100 GB/mo soft, 1 GB size):** https://docs.github.com/en/pages/getting-started-with-github-pages/about-github-pages#usage-limits
- **Render Free Tier Limits (512 MB RAM, ~0.1 CPU, 15-min spin-down, 5 GB/mo Hobby bandwidth, no card):** https://render.com/docs/free and https://render.com/pricing
- **Hugging Face Spaces Hardware & Billing Policy (Docker Spaces plan requirement):** https://huggingface.co/docs/hub/spaces-overview and https://huggingface.co/docs/hub/spaces-sdks-docker
- **Oracle Cloud Free Tier FAQ (card verification required):** https://www.oracle.com/cloud/free/faq/
- **Google Cloud Free Program (Cloud Billing account required):** https://cloud.google.com/free/docs/free-cloud-features
- **Vercel Functions Limits (Fluid Compute 300 s, 4.5 MB payload cap):** https://vercel.com/docs/functions/limitations
- **Turso Pricing (5 GB free, no card):** https://turso.tech/pricing
- **Neon Plans (1 GB free, no card):** https://neon.tech/docs/introduction/plans
- **Supabase Pricing (500 MB DB / 1 GB Storage / 5 GB egress, pauses after 7 days):** https://supabase.com/pricing

### 2.3 Terms of Service & Acceptable Use Reality

- Most cloud providers (Render AUP, Cloudflare Terms, GitHub Pages ToS) prohibit **copyright infringement**, **open/abusive bandwidth proxying**, and **high-volume scraping** of third-party platforms.
- Operating an open public media-downloading endpoint invites automated abuse (bots scraping YouTube/TikTok through your server IP), which can lead to rapid account suspension even at $0.
- Therefore, any $0 public beta must enforce strict anti-bot controls (Cloudflare Turnstile), strict file/quota caps, and clear responsible-use boundaries.

---

## 3. Phase C — Real Resource Estimates & Local Benchmarks

### 3.1 Safe Local Synthetic FFmpeg Measurements

Measured locally on **2026-11-22** using `os.wait4()` kernel `rusage` (`ru_maxrss`, user+sys CPU time) against a locally generated synthetic **9.99 MB, 15-second 720p30 H.264/AAC MP4** (zero external network traffic, zero impact on `nexus-media.service`):

| Operation | Local Wall Time | CPU Time | Peak RAM (`max_rss`) | Output Size | Viable on Render Free (`0.1 vCPU` / `512 MB RAM`)? |
| :--- | :---: | :---: | :---: | :---: | :--- |
| **MP4 Remux (`-c copy -movflags +faststart`)** | `0.04 s` | `0.03 s` | **54.7 MB** | 9.99 MB | **Yes** (`~0.3 s` CPU, total container RAM `~145 MB`) |
| **MP3 192 kbps Export (`libmp3lame`)** | `0.05 s` | `0.06 s` | **56.4 MB** | 0.35 MB | **Yes** (`~0.6 s` CPU, total container RAM `~150 MB`) |
| **H.264 Transcode (`libx264 veryfast`, default threads)** | `0.44 s` | `4.09 s` | **422.0 MB** | 5.23 MB | **NO — OOMKill** (`422 MB` FFmpeg + `~90 MB` Python/FastAPI > `512 MB`) |
| **H.264 Transcode (`libx264 veryfast -threads 1`)** | `0.78 s` | `3.36 s` | **371.1 MB** | 5.23 MB | **NO — Unsafe** (`~460–520 MB` total RAM + `~34 s` wall time per 15 s of 720p → `> 2 min` per 1-minute clip) |

### 3.2 Workload Estimates Across Scenarios (on Render Free: `0.1 vCPU`, `512 MB RAM`, `5 GB/mo` Egress)

| Scenario | Inbound Traffic | Outbound Egress (Billed/Counted) | Peak Disk (`tmp_jobs`) | Peak Total RAM (FastAPI + yt-dlp/FFmpeg) | Est. Processing Time (`0.1 vCPU`) | Max Monthly Jobs Inside `5 GB` Egress | Verdict at $0 |
| :--- | :---: | :---: | :---: | :---: | :---: | :---: | :--- |
| **Small Image (`2 MB` JPG/PNG/WebP)** | 2 MB | 2 MB | ~4 MB | ~115 MB | 1–3 s | ~2,400 / mo | **Feasible** |
| **10 MB Video (MP4 Remux copy-only)** | 10 MB | 10 MB | ~20 MB | ~155 MB | 3–8 s | ~480 / mo (~16/day) | **Feasible (strictly quota-capped)** |
| **10 MB Audio Export (MP3 192k, ~5 min)** | ~7–10 MB | ~7 MB | ~17 MB | ~160 MB | 4–10 s | ~700 / mo (~23/day) | **Feasible (strictly quota-capped)** |
| **10 MB Video (Full H.264 Transcode)** | 10 MB | ~6 MB | ~16 MB | **~460–512+ MB** | 35–120 s | N/A | **UNSAFE (OOMKill risk)** |
| **100 MB Video (Remux or Transcode)** | 100 MB | 100 MB | ~200 MB | ~200–550+ MB | 30 s – 10+ min | **~50 / mo (< 2/day!)** | **NOT FEASIBLE at $0** |
| **3 Concurrent Users (Current Default)** | 30–300 MB | 30–300 MB | 60–600 MB | **> 512 MB (OOM)** | Severe CPU thrash | Exhausted in hours | **NOT FEASIBLE** (must cap concurrency to `1`) |

### 3.3 Key Resource Conclusions

1. **RAM (`512 MB`) forbids server-side video re-encoding (`libx264`).** Only **remux/copy MP4**, **MP3 audio encoding**, and **original image verification** stay safely under `200 MB` total RSS (with `max_concurrent_jobs = 1`).
2. **Outbound bandwidth (`5 GB/month` on Render Free)** is the single hardest bottleneck. Without an application-level daily/monthly egress budget and file size cap (`<= 25 MB`), a handful of 100 MB downloads will suspend the entire service for the rest of the month.
3. **Ephemeral disk** requires short TTLs (`10–15 minutes`), immediate deletion of intermediate `source_stream.*` files, and a strict global `tmp_jobs` size ceiling (`<= 150 MB`).
4. **Cold starts (`30–60 seconds` after 15 min idle)** mean the frontend must show an honest *"Waking cloud node..."* status instead of treating cold starts as an error.

---

## 4. Provider & Platform Constraints (Honest Reality)

- **TikTok:** Locally blocked at the host ISP TLS layer (`504 SOURCE_NETWORK_TIMEOUT`). Cloud migration does **not** guarantee TikTok will work — TikTok frequently blocks cloud datacenter IP ranges with captchas or empty responses (`403 SOURCE_RESTRICTED`).
- **YouTube & Instagram:** Cloud datacenter IPs (including Render's AWS/GCP infrastructure) are frequently challenged by YouTube (`Sign in to confirm you're not a bot`) and Instagram (login walls). Because NEXUS Media strictly refuses cookie harvesting and authentication bypass, **public cloud success rates for YouTube/Instagram will be lower and less predictable than self-hosted residential PCs**.
- **Best-performing cloud beta sources:** Permitted direct media URLs (`.mp4`, `.mp3`, `.jpg`, `.png`, `.webp`), open-licensed archives (Wikimedia Commons, Archive.org), and public Pinterest image pins — plus best-effort public YouTube when not bot-challenged.
- **M7.6 iPhone Acceptance:** Physical iPhone Safari/PWA download acceptance remains **pending owner verification** and must be completed before promoting any public cloud beta.

---

## 5. Final Feasibility Decision

### Verdict: **`LIMITED GO`**

- **Full intended product at $0 (100+ MB videos, server-side transcoding, 24/7 no-sleep availability, reliable YouTube/TikTok/Instagram for arbitrary public traffic):** **NOT FEASIBLE** under strict `$0` / no-credit-card constraints.
- **Restricted $0 Public Beta / Demo (Cloudflare Pages frontend + Render Free Docker backend, copy-only MP4 / MP3 / original images, `<= 25 MB`, `1` concurrent job, strict daily egress budget, Turnstile anti-bot, per-session job isolation, honest cold-start UX):** **FEASIBLE** with **zero risk of surprise charges** (no payment method attached; hard suspension at Render's 5 GB limit).
- **Strategic Positioning:** Position the `$0` cloud deployment honestly as **"NEXUS Media Cloud Beta (Limited)"** for quick testing and small permitted files, while keeping **Self-Hosted NEXUS Media** as the full-power path for large videos, full H.264 transcoding, private residential IP reliability, and unlimited local bandwidth.
