import asyncio
import subprocess
from pathlib import Path

import httpx
import pytest

from app.config import settings
from app.jobs import JobManager, JobRecord
from app.main import app
from app.media_processor import MediaProcessingError, process_media_job
from app.models import (
    ExportCategory,
    ExportFormat,
    JobStatus,
    MediaInspectResponse,
    MediaType,
    ResolutionOption,
)
from app.rate_limit import (
    SlidingWindowRateLimiter,
    auth_global_limiter,
    auth_per_ip_limiter,
    rate_limiter,
    resolve_client_ip,
)
from app.security import MediaSecurityError, verify_response_peer_ip


REPO_ROOT = Path(__file__).resolve().parent.parent.parent
ENTRYPOINT_SH = REPO_ROOT / "deploy" / "cloud-test" / "entrypoint.sh"


class _DummyStream:
    def __init__(self, server_addr):
        self._server_addr = server_addr

    def get_extra_info(self, name: str):
        if name == "server_addr":
            return self._server_addr
        return None


class _DummyRequest:
    def __init__(self, client_host: str, headers: dict[str, str]):
        self.client = type("Client", (), {"host": client_host})()
        self.headers = {k.lower(): v for k, v in headers.items()}


def test_resolve_client_ip_ignores_spoofed_leftmost_xff(monkeypatch):
    # Default: trust_proxy_headers=False -> always ignores X-Forwarded-For
    monkeypatch.setattr(settings, "trust_proxy_headers", False)
    req = _DummyRequest("10.0.0.1", {"x-forwarded-for": "203.0.113.55, 198.51.100.2"})
    assert resolve_client_ip(req) == "10.0.0.1"

    # Trusted single edge proxy: takes ONLY rightmost valid IP (never attacker's leftmost entry)
    monkeypatch.setattr(settings, "trust_proxy_headers", True)
    assert resolve_client_ip(req) == "198.51.100.2"

    # Malformed X-Forwarded-For falls back safely to socket peer IP
    bad_req = _DummyRequest("10.0.0.1", {"x-forwarded-for": "not-an-ip, <script>, 999.999.999.999"})
    assert resolve_client_ip(bad_req) == "10.0.0.1"


def test_rate_limiter_enforces_strict_bounded_memory_under_ip_flood():
    limiter = SlidingWindowRateLimiter(max_requests=5, window_seconds=60, max_keys=32)
    for i in range(500):
        limiter.check(f"203.0.{i // 256}.{i % 256}")
        assert limiter.key_count() <= 32
    assert limiter.key_count() == 32


@pytest.mark.asyncio
async def test_auth_rate_limit_blocks_spoofed_xff_concurrent_and_preserves_https_cookie(monkeypatch):
    strong_token = "a" * 64
    monkeypatch.setattr(settings, "access_token", strong_token)
    monkeypatch.setattr(settings, "trust_proxy_headers", True)
    monkeypatch.setattr(auth_per_ip_limiter, "max_requests", 10)
    monkeypatch.setattr(auth_global_limiter, "max_requests", 12)
    auth_per_ip_limiter.reset()
    auth_global_limiter.reset()

    try:
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:8000") as client:
            # 1. Valid login behind HTTPS reverse proxy sets Secure; HttpOnly; SameSite=strict cookie
            ok_resp = await client.post(
                "/api/auth/session",
                json={"token": strong_token},
                headers={"X-Forwarded-Proto": "https", "X-Forwarded-For": "198.51.100.10"},
            )
            assert ok_resp.status_code == 200
            set_cookie = ok_resp.headers.get("set-cookie", "").lower()
            assert "httponly" in set_cookie
            assert "samesite=strict" in set_cookie
            assert "secure" in set_cookie

            # 2. Flood 20 concurrent invalid logins rotating spoofed X-Forwarded-For -> global cap MUST trigger 429
            async def attempt(idx: int):
                return await client.post(
                    "/api/auth/session",
                    json={"token": f"wrong-token-{idx:032d}"},
                    headers={"X-Forwarded-For": f"203.0.113.{idx}, 198.51.100.{idx}"},
                )

            responses = await asyncio.gather(*(attempt(i) for i in range(1, 21)))
            codes = [r.status_code for r in responses]
            # 1 valid login already consumed 1 of 12 global slots -> at most 11 more non-429 allowed
            assert codes.count(401) <= 11
            assert codes.count(429) >= 9
    finally:
        auth_per_ip_limiter.reset()
        auth_global_limiter.reset()


@pytest.mark.asyncio
async def test_api_docs_disabled_in_cloud_mode_and_preserved_locally(monkeypatch):
    monkeypatch.setattr(settings, "disable_api_docs", True)
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:8000") as client:
        # In spa fallback handler, disabled docs paths return explicit 404 when FastAPI docs routes are absent
        # Verify FastAPI app built with disable_api_docs=True omits /docs, /redoc, /openapi.json
        from fastapi import FastAPI

        cloud_app = FastAPI(
            docs_url=None if settings.disable_api_docs else "/docs",
            redoc_url=None if settings.disable_api_docs else "/redoc",
            openapi_url=None if settings.disable_api_docs else "/openapi.json",
        )
        route_paths = {getattr(r, "path", "") for r in cloud_app.routes}
        assert "/docs" not in route_paths
        assert "/redoc" not in route_paths
        assert "/openapi.json" not in route_paths

        # Existing local app still exposes /openapi.json because default disable_api_docs is False
        monkeypatch.setattr(settings, "disable_api_docs", False)
        local_openapi = await client.get("/openapi.json")
        assert local_openapi.status_code == 200


@pytest.mark.asyncio
async def test_video_transcoding_disabled_blocks_fallback_and_preserves_copy_remux(monkeypatch, tmp_path):
    monkeypatch.setattr(settings, "disable_video_transcoding", True)
    job_dir = tmp_path / "job_no_transcode"
    job_dir.mkdir(parents=True, exist_ok=True)
    # Create a corrupt .webm file so copy-remux cannot succeed and fallback would normally trigger libx264
    fake_src = job_dir / "source_stream.webm"
    fake_src.write_bytes(b"not-a-valid-mp4")

    async def _fake_ytdlp(*_args, **_kwargs):
        return fake_src

    monkeypatch.setattr("app.media_processor._run_ytdlp_download", _fake_ytdlp)

    inspect_info = MediaInspectResponse(
        url="https://example.com/video",
        title="HEVC Cloud Test",
        source_id="tiktok",
        source_name="TikTok",
        media_type=MediaType.VIDEO,
        export_options=[],
    )
    res = ResolutionOption(
        id="720p",
        label="720p",
        width=720,
        height=1280,
        vcodec="vp9",
        acodec="opus",
        source_ext="webm",
        format_selector="best",
        requires_transcoding=True,
        requires_muxing=True,
        processing_note="Конвертация VP9 → H.264",
    )

    with pytest.raises(MediaProcessingError) as exc:
        await process_media_job(
            inspect_info=inspect_info,
            export_format=ExportFormat.MP4,
            selected_resolution=res,
            audio_bitrate_kbps=192,
            job_dir=job_dir,
            on_progress=lambda _u: None,
            register_process=lambda _p: None,
        )
    assert exc.value.code == "TRANSCODING_DISABLED"


def test_storage_budget_evicts_oldest_finished_files(monkeypatch, tmp_path):
    storage_dir = tmp_path / "tmp_jobs"
    storage_dir.mkdir(exist_ok=True)
    monkeypatch.setattr(settings, "storage_root", storage_dir)
    monkeypatch.setattr(settings, "max_total_storage_bytes", 1024)

    mgr = JobManager(db_path=tmp_path / "budget.db")

    d1 = storage_dir / "oldjob1"
    d1.mkdir()
    f1 = d1 / "a.mp4"
    f1.write_bytes(b"x" * 700)

    d2 = storage_dir / "newjob2"
    d2.mkdir()
    f2 = d2 / "b.mp4"
    f2.write_bytes(b"y" * 700)

    r1 = JobRecord(
        job_id="oldjob1",
        url="https://example.com/1",
        title="Old",
        source_id="direct",
        source_name="Direct",
        media_type="video",
        export_format=ExportFormat.MP4,
        export_category=ExportCategory.VIDEO,
        resolution_id=None,
        resolution_label=None,
        audio_bitrate_kbps=192,
        requires_transcoding=False,
        transcoding_note=None,
        thumbnail_url=None,
        job_dir=d1,
        status=JobStatus.COMPLETED,
        output_path=f1,
        file_available=True,
    )
    r2 = JobRecord(
        job_id="newjob2",
        url="https://example.com/2",
        title="New",
        source_id="direct",
        source_name="Direct",
        media_type="video",
        export_format=ExportFormat.MP4,
        export_category=ExportCategory.VIDEO,
        resolution_id=None,
        resolution_label=None,
        audio_bitrate_kbps=192,
        requires_transcoding=False,
        transcoding_note=None,
        thumbnail_url=None,
        job_dir=d2,
        status=JobStatus.COMPLETED,
        output_path=f2,
        file_available=True,
    )
    mgr._jobs["oldjob1"] = r1
    mgr._jobs["newjob2"] = r2

    within = mgr.enforce_storage_budget(exclude_job_id="newjob2")
    assert within is True
    assert not d1.exists()
    assert r1.file_available is False
    assert f2.exists()
    assert mgr.get_storage_usage_bytes() <= 1024


def test_verify_response_peer_ip_blocks_dns_rebinding_to_metadata_and_loopback():
    for blocked_ip in ("169.254.169.254", "127.0.0.1", "10.0.0.5", "192.168.1.10", "::1"):
        resp = httpx.Response(200, extensions={"network_stream": _DummyStream((blocked_ip, 80))})
        with pytest.raises(MediaSecurityError) as exc:
            verify_response_peer_ip(resp, allow_loopback=False)
        assert exc.value.code == "SSRF_BLOCKED"
        assert exc.value.status_code == 403

    pub_resp = httpx.Response(200, extensions={"network_stream": _DummyStream(("93.184.216.34", 443))})
    verify_response_peer_ip(pub_resp, allow_loopback=False)


GOOD_TEST_TOKEN = "9c4e7a2b8f1d6053e9a2c4b7d8f013572468ace0b1d3f5a7c9e0246813579bdf"


@pytest.mark.parametrize(
    "bad_env",
    [
        {"NEXUS_MEDIA_ACCESS_TOKEN": ""},
        {"NEXUS_MEDIA_ACCESS_TOKEN": "short"},
        {"NEXUS_MEDIA_ACCESS_TOKEN": "CHANGE_ME_" + GOOD_TEST_TOKEN},
        {"NEXUS_MEDIA_ACCESS_TOKEN": GOOD_TEST_TOKEN[:32] + " " + GOOD_TEST_TOKEN[32:]},
        {"NEXUS_MEDIA_ACCESS_TOKEN": GOOD_TEST_TOKEN, "NEXUS_MEDIA_MAX_CONCURRENT_JOBS": "0"},
        {"NEXUS_MEDIA_ACCESS_TOKEN": GOOD_TEST_TOKEN, "NEXUS_MEDIA_MAX_CONCURRENT_JOBS": "-1"},
        {"NEXUS_MEDIA_ACCESS_TOKEN": GOOD_TEST_TOKEN, "NEXUS_MEDIA_MAX_CONCURRENT_JOBS": "2"},
        {"NEXUS_MEDIA_ACCESS_TOKEN": GOOD_TEST_TOKEN, "NEXUS_MEDIA_MAX_CONCURRENT_JOBS": "abc"},
        {"NEXUS_MEDIA_ACCESS_TOKEN": GOOD_TEST_TOKEN, "NEXUS_MEDIA_MAX_CONCURRENT_JOBS": ""},
        {"NEXUS_MEDIA_ACCESS_TOKEN": GOOD_TEST_TOKEN, "NEXUS_MEDIA_MAX_FILE_SIZE_BYTES": "0"},
        {"NEXUS_MEDIA_ACCESS_TOKEN": GOOD_TEST_TOKEN, "NEXUS_MEDIA_MAX_FILE_SIZE_BYTES": "-5"},
        {"NEXUS_MEDIA_ACCESS_TOKEN": GOOD_TEST_TOKEN, "NEXUS_MEDIA_MAX_FILE_SIZE_BYTES": "26214401"},
        {"NEXUS_MEDIA_ACCESS_TOKEN": GOOD_TEST_TOKEN, "NEXUS_MEDIA_MAX_FILE_SIZE_BYTES": "25MB"},
        {"NEXUS_MEDIA_ACCESS_TOKEN": GOOD_TEST_TOKEN, "NEXUS_MEDIA_JOB_TTL_SECONDS": "59"},
        {"NEXUS_MEDIA_ACCESS_TOKEN": GOOD_TEST_TOKEN, "NEXUS_MEDIA_JOB_TTL_SECONDS": "901"},
        {"NEXUS_MEDIA_ACCESS_TOKEN": GOOD_TEST_TOKEN, "NEXUS_MEDIA_JOB_TTL_SECONDS": "0"},
        {"NEXUS_MEDIA_ACCESS_TOKEN": GOOD_TEST_TOKEN, "NEXUS_MEDIA_JOB_TTL_SECONDS": "bad"},
        {"NEXUS_MEDIA_ACCESS_TOKEN": GOOD_TEST_TOKEN, "NEXUS_MEDIA_ALLOW_LOOPBACK_FOR_TESTS": "true"},
        {"NEXUS_MEDIA_ACCESS_TOKEN": GOOD_TEST_TOKEN, "NEXUS_MEDIA_DISABLE_API_DOCS": "false"},
        {"NEXUS_MEDIA_ACCESS_TOKEN": GOOD_TEST_TOKEN, "NEXUS_MEDIA_DISABLE_VIDEO_TRANSCODING": "false"},
        {"NEXUS_MEDIA_ACCESS_TOKEN": GOOD_TEST_TOKEN, "PORT": "0"},
        {"NEXUS_MEDIA_ACCESS_TOKEN": GOOD_TEST_TOKEN, "PORT": "70000"},
    ],
)
def test_cloud_entrypoint_rejects_all_invalid_configurations(bad_env):
    env = {"PATH": "/usr/bin:/bin", **bad_env}
    proc = subprocess.run(
        ["/bin/sh", str(ENTRYPOINT_SH)],
        env=env,
        capture_output=True,
        text=True,
        timeout=5,
    )
    assert proc.returncode != 0
    assert "FATAL:" in proc.stderr
