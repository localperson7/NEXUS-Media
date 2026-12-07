import httpx
import pytest

from app.config import settings
from app.main import app
from app.security import (
    MediaSecurityError,
    sanitize_thumbnail_url,
    validate_extracted_media_urls,
)


@pytest.mark.asyncio
async def test_unified_production_server_routes_and_headers():
    """Verify FastAPI serves built React frontend, PWA assets, SPA fallback, and strict /api 404 isolation."""
    assert (settings.frontend_dist_dir / "index.html").is_file(), "Run `npm run build` in frontend/ first"
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:8000") as client:
        # 1. Root SPA index.html (both GET and HEAD)
        root_resp = await client.get("/")
        assert root_resp.status_code == 200
        assert "text/html" in root_resp.headers["content-type"]
        assert "NEXUS Media" in root_resp.text
        head_resp = await client.head("/")
        assert head_resp.status_code == 200
        assert root_resp.headers["x-content-type-options"] == "nosniff"
        assert root_resp.headers["x-frame-options"] == "DENY"
        assert root_resp.headers["referrer-policy"] == "no-referrer"
        assert "no-cache" in root_resp.headers["cache-control"]

        # 2. PWA Manifest & Service Worker under same origin
        manifest_resp = await client.get("/manifest.webmanifest")
        assert manifest_resp.status_code == 200
        assert "manifest+json" in manifest_resp.headers["content-type"]
        assert "no-cache" in manifest_resp.headers["cache-control"]
        assert manifest_resp.json()["display"] == "standalone"

        sw_resp = await client.get("/sw.js")
        assert sw_resp.status_code == 200
        assert "no-cache" in sw_resp.headers["cache-control"]
        assert "CACHE_NAME" in sw_resp.text

        icon_resp = await client.get("/apple-touch-icon.png")
        assert icon_resp.status_code == 200
        assert icon_resp.content.startswith(b"\x89PNG")

        # 3. Client-side navigation fallback serves index.html
        spa_resp = await client.get("/history/recent")
        assert spa_resp.status_code == 200
        assert "text/html" in spa_resp.headers["content-type"]

        # 4. Unknown /api/* route MUST return JSON 404, NEVER index.html
        api_404 = await client.get("/api/does-not-exist")
        assert api_404.status_code == 404
        assert api_404.json()["code"] == "API_ROUTE_NOT_FOUND"

        # 5. Path traversal attempt cannot escape frontend/dist
        traversal = await client.get("/..%2fbackend/pyproject.toml")
        assert traversal.status_code == 200
        assert "[project]" not in traversal.text


@pytest.mark.asyncio
async def test_private_access_token_cookie_auth_and_lockout(monkeypatch: pytest.MonkeyPatch):
    """Verify optional NEXUS_MEDIA_ACCESS_TOKEN protects API/SSE with HttpOnly SameSite=Strict cookie."""
    monkeypatch.setattr(settings, "access_token", "my-private-tailnet-code-99")
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:8000") as client:
        # Unauthenticated status check
        st0 = await client.get("/api/auth/status")
        assert st0.status_code == 200
        assert st0.json() == {"auth_required": True, "authenticated": False}

        # Protected endpoints reject unauthenticated calls with 401
        for path in ("/api/jobs", "/api/providers", "/api/jobs/events"):
            denied = await client.get(path)
            assert denied.status_code == 401
            assert denied.json()["detail"]["code"] == "AUTH_REQUIRED"

        # Wrong token rejected
        bad_login = await client.post("/api/auth/session", json={"token": "wrong-code"})
        assert bad_login.status_code == 401
        assert bad_login.json()["detail"]["code"] == "INVALID_ACCESS_TOKEN"

        # Correct token sets HttpOnly cookie & unlocks API
        ok_login = await client.post("/api/auth/session", json={"token": "my-private-tailnet-code-99"})
        assert ok_login.status_code == 200
        assert ok_login.json()["authenticated"] is True
        set_cookie = ok_login.headers.get("set-cookie", "")
        assert "httponly" in set_cookie.lower()
        assert "samesite=strict" in set_cookie.lower()
        # Token itself must NEVER be placed verbatim into the cookie!
        assert "my-private-tailnet-code-99" not in set_cookie

        # Authenticated API call succeeds via cookie
        jobs_ok = await client.get("/api/jobs")
        assert jobs_ok.status_code == 200

        # Logout clears cookie and re-locks API
        out = await client.post("/api/auth/logout")
        assert out.status_code == 200
        jobs_locked = await client.get("/api/jobs")
        assert jobs_locked.status_code == 401


def test_ytdlp_extracted_internal_urls_blocked_by_ssrf():
    """Ensure malicious stream URLs extracted by external tools (yt-dlp) cannot reach internal networks."""
    malicious_payloads = [
        {"url": "http://169.254.169.254/latest/meta-data/"},
        {"manifest_url": "http://127.0.0.1:8000/api/health"},
        {"formats": [{"url": "file:///etc/passwd"}]},
        {"formats": [{"url": "http://10.0.0.5/internal-stream.m3u8"}]},
        {"requested_formats": [{"url": "http://192.168.1.1/private.mp4"}]},
    ]
    for payload in malicious_payloads:
        with pytest.raises(MediaSecurityError) as exc_info:
            validate_extracted_media_urls(payload, allow_loopback=False)
        assert exc_info.value.code in {"SSRF_BLOCKED", "UNSUPPORTED_PROTOCOL"}


def test_validate_extracted_media_urls_prunes_dead_cdn_shard_without_weakening_ssrf(
    monkeypatch: pytest.MonkeyPatch,
):
    """Dead alternate CDN shards (DNS failure) are pruned when valid public streams exist, while SSRF still fails closed."""
    import socket

    def fake_getaddrinfo(host, port, *args, **kwargs):
        if host == "dead-shard.cdn.example":
            raise socket.gaierror(-2, "Name or service not known")
        if host == "good-shard.cdn.example":
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 443))]
        if host == "internal-rebind.cdn.example":
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("169.254.169.254", 80))]
        raise socket.gaierror(-2, "Name or service not known")

    monkeypatch.setattr(socket, "getaddrinfo", fake_getaddrinfo)

    # 1. Mixed dead alternate shard + reachable public shard -> dead shard pruned, good shard kept
    info_mixed = {
        "webpage_url": "https://good-shard.cdn.example/reel/123",
        "formats": [
            {"format_id": "dead-1", "url": "https://dead-shard.cdn.example/v.mp4"},
            {"format_id": "good-1", "url": "https://good-shard.cdn.example/v.mp4"},
        ],
    }
    validate_extracted_media_urls(info_mixed, allow_loopback=False)
    assert [f["format_id"] for f in info_mixed["formats"]] == ["good-1"]

    # 2. Mixed good shard + SSRF internal IP -> MUST fail closed with SSRF_BLOCKED
    info_ssrf = {
        "formats": [
            {"format_id": "good-1", "url": "https://good-shard.cdn.example/v.mp4"},
            {"format_id": "evil-1", "url": "http://internal-rebind.cdn.example/meta"},
        ],
    }
    with pytest.raises(MediaSecurityError) as ssrf_exc:
        validate_extracted_media_urls(info_ssrf, allow_loopback=False)
    assert ssrf_exc.value.code == "SSRF_BLOCKED"

    # 3. ALL formats dead DNS -> MUST still raise DNS_RESOLUTION_FAILED
    info_all_dead = {
        "formats": [
            {"format_id": "dead-1", "url": "https://dead-shard.cdn.example/v1.mp4"},
            {"format_id": "dead-2", "url": "https://dead-shard.cdn.example/v2.mp4"},
        ],
    }
    with pytest.raises(MediaSecurityError) as dns_exc:
        validate_extracted_media_urls(info_all_dead, allow_loopback=False)
    assert dns_exc.value.code == "DNS_RESOLUTION_FAILED"


def test_thumbnail_url_sanitization():
    assert sanitize_thumbnail_url("https://i.ytimg.com/vi/abc/hqdefault.jpg") == "https://i.ytimg.com/vi/abc/hqdefault.jpg"
    assert sanitize_thumbnail_url("javascript:alert(1)") is None
    assert sanitize_thumbnail_url("data:text/html,<script>alert(1)</script>") is None
    assert sanitize_thumbnail_url("file:///etc/passwd") is None


@pytest.mark.asyncio
async def test_authenticated_download_headers_dispositions_and_expiration(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path,
):
    """Verify authenticated GET/HEAD download headers, attachment/inline dispositions, UTF-8 filenames, and 410 expiry."""
    from app.jobs import JobRecord, job_manager
    from app.models import ExportCategory, ExportFormat, JobStatus, MediaType

    monkeypatch.setattr(settings, "access_token", "ios-test-token-77")

    job_dir = tmp_path / "dl_job"
    job_dir.mkdir()
    sample_mp4 = job_dir / "output.mp4"
    payload = b"\x00\x00\x00\x18ftypmp42" + b"\x00" * 1024
    sample_mp4.write_bytes(payload)

    record = JobRecord(
        job_id="iosdltest001",
        url="https://example.org/video.mp4",
        title="Тестовое видео iOS (720p)",
        source_id="direct",
        source_name="Прямой видеофайл",
        media_type=MediaType.VIDEO,
        export_format=ExportFormat.MP4,
        export_category=ExportCategory.VIDEO,
        resolution_id="720p",
        resolution_label="720p HD",
        audio_bitrate_kbps=192,
        requires_transcoding=False,
        transcoding_note=None,
        thumbnail_url=None,
        status=JobStatus.COMPLETED,
        progress_percent=100.0,
        progress_known=True,
        stage_label="Готово к скачиванию",
        filename="Тестовое видео iOS (720p).mp4",
        output_ext="mp4",
        output_path=sample_mp4,
        job_dir=job_dir,
        file_size_bytes=len(payload),
        file_available=True,
        file_expired=False,
    )
    job_manager._jobs[record.job_id] = record

    try:
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:8000") as client:
            # 1. Unauthenticated download must be rejected with 401
            unauth = await client.get(f"/api/jobs/{record.job_id}/download")
            assert unauth.status_code == 401

            # 2. Authenticate via session cookie
            login = await client.post("/api/auth/session", json={"token": "ios-test-token-77"})
            assert login.status_code == 200

            # 3. Default download (attachment) returns full headers & UTF-8 filename*
            att = await client.get(f"/api/jobs/{record.job_id}/download")
            assert att.status_code == 200
            assert att.content == payload
            assert att.headers["content-type"] == "video/mp4"
            assert att.headers["content-length"] == str(len(payload))
            assert att.headers["accept-ranges"] == "bytes"
            assert att.headers["cache-control"] == "no-store, private"
            assert att.headers["x-content-type-options"] == "nosniff"
            cd_att = att.headers["content-disposition"]
            assert cd_att.startswith('attachment; filename="iOS_720p.mp4"; filename*=UTF-8\'\'')
            assert "%D0%A2%D0%B5%D1%81%D1%82%D0%BE%D0%B2%D0%BE%D0%B5" in cd_att

            # 4. Inline disposition for iOS Safari native viewer
            inl = await client.get(f"/api/jobs/{record.job_id}/download?disposition=inline")
            assert inl.status_code == 200
            assert inl.headers["content-type"] == "video/mp4"
            assert inl.headers["content-length"] == str(len(payload))
            assert inl.headers["content-disposition"].startswith("inline; filename=")

            # 4b. Force download mode sends octet-stream + attachment for iOS Safari Download Manager
            forced = await client.get(f"/api/jobs/{record.job_id}/download?force_download=1")
            assert forced.status_code == 200
            assert forced.content == payload
            assert forced.headers["content-type"] == "application/octet-stream"
            assert forced.headers["accept-ranges"] == "bytes"
            assert forced.headers["x-content-type-options"] == "nosniff"
            assert forced.headers["content-disposition"].startswith('attachment; filename="iOS_720p.mp4"')

            # 4c. Inline disposition ignores force_download so video preview MIME stays intact
            inl_forced = await client.get(
                f"/api/jobs/{record.job_id}/download?disposition=inline&force_download=1"
            )
            assert inl_forced.status_code == 200
            assert inl_forced.headers["content-type"] == "video/mp4"
            assert inl_forced.headers["content-disposition"].startswith("inline; ")

            # 4d. HTTP Range requests (206 Partial Content + 416 invalid range) for streaming
            partial = await client.get(
                f"/api/jobs/{record.job_id}/download?force_download=1",
                headers={"Range": "bytes=0-15"},
            )
            assert partial.status_code == 206
            assert partial.content == payload[:16]
            assert partial.headers["content-range"] == f"bytes 0-15/{len(payload)}"
            assert partial.headers["content-length"] == "16"

            invalid_range = await client.get(
                f"/api/jobs/{record.job_id}/download",
                headers={"Range": "bytes=999999-"},
            )
            assert invalid_range.status_code == 416

            # 5. HEAD request supported cleanly
            head = await client.head(f"/api/jobs/{record.job_id}/download?disposition=inline")
            assert head.status_code == 200
            assert head.headers["content-length"] == str(len(payload))
            assert head.headers["content-disposition"].startswith("inline; ")

            # 6. Invalid disposition rejected by FastAPI validation (no header injection)
            bad = await client.get(f"/api/jobs/{record.job_id}/download?disposition=evil%0d%0aX-Test:1")
            assert bad.status_code == 422

            # 6b. Missing job returns 404 JOB_NOT_FOUND
            missing = await client.get("/api/jobs/nonexistent999/download")
            assert missing.status_code == 404
            assert missing.json()["detail"]["code"] == "JOB_NOT_FOUND"

            # 7. Expired/removed file returns 410 FILE_EXPIRED
            sample_mp4.unlink()
            record.file_available = False
            record.file_expired = True
            expired = await client.get(f"/api/jobs/{record.job_id}/download")
            assert expired.status_code == 410
            assert expired.json()["detail"]["code"] == "FILE_EXPIRED"
    finally:
        job_manager._jobs.pop(record.job_id, None)


@pytest.mark.asyncio
async def test_large_sparse_file_range_streaming_without_full_buffering(monkeypatch, tmp_path):
    """M7.6.1: Verify 100 MB sparse file streams via HEAD and 206 Range cleanly without full read."""
    import os
    from app.jobs import JobRecord, job_manager
    from app.models import ExportCategory, ExportFormat, JobStatus, MediaType

    monkeypatch.setattr(settings, "access_token", "")
    job_dir = tmp_path / "largejob0001"
    job_dir.mkdir(parents=True, exist_ok=True)
    sparse_mp4 = job_dir / "large_100mb.mp4"
    target_size = 100 * 1024 * 1024  # 100 MiB sparse fixture (~0 real disk blocks)
    with open(sparse_mp4, "wb") as f:
        f.write(b"\x00\x00\x00\x18ftypmp42")
        f.truncate(target_size)

    record = JobRecord(
        job_id="largejob0001",
        url="https://example.com/large.mp4",
        title="Large 100MB Sample",
        source_id="direct",
        source_name="Прямой видеофайл",
        media_type=MediaType.VIDEO,
        export_format=ExportFormat.MP4,
        export_category=ExportCategory.VIDEO,
        resolution_id="1080p",
        resolution_label="1080p Full HD",
        audio_bitrate_kbps=192,
        requires_transcoding=False,
        transcoding_note=None,
        thumbnail_url=None,
        status=JobStatus.COMPLETED,
        progress_percent=100.0,
        progress_known=True,
        stage_label="Готово к скачиванию",
        filename="Large 100MB Sample.mp4",
        output_ext="mp4",
        output_path=sparse_mp4,
        job_dir=job_dir,
        file_size_bytes=os.path.getsize(sparse_mp4),
        file_available=True,
        file_expired=False,
    )
    job_manager._jobs[record.job_id] = record

    try:
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:8000") as client:
            head = await client.head(f"/api/jobs/{record.job_id}/download?force_download=1")
            assert head.status_code == 200
            assert head.headers["content-length"] == str(target_size)
            assert head.headers["content-type"] == "application/octet-stream"
            assert head.headers["accept-ranges"] == "bytes"

            chunk = await client.get(
                f"/api/jobs/{record.job_id}/download?force_download=1",
                headers={"Range": "bytes=0-65535"},
            )
            assert chunk.status_code == 206
            assert len(chunk.content) == 65536
            assert chunk.content.startswith(b"\x00\x00\x00\x18ftypmp42")
            assert chunk.headers["content-range"] == f"bytes 0-65535/{target_size}"
    finally:
        job_manager._jobs.pop(record.job_id, None)
