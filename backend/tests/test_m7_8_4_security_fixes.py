import asyncio
import http.server
import socket
import socketserver
import subprocess
import sys
import threading
from pathlib import Path

import httpx
import pytest
from pydantic import ValidationError

from app.auth import SESSION_COOKIE_NAME, _compute_session_mac
from app.config import Settings, settings
from app.egress_proxy import SSRFGuardedEgressProxy
from app.jobs import JobManager, JobQueueFullError, JobRecord, StorageBudgetExceededError, job_manager
from app.main import _periodic_cleanup_loop, app
from app.media_processor import MediaProcessingError, _run_ytdlp_download, process_media_job
from app.models import (
    CreateJobRequest,
    ExportCategory,
    ExportFormat,
    JobStatus,
    MediaInspectResponse,
    MediaType,
)
from app.providers.direct import DirectMediaProvider
from app.rate_limit import (
    auth_global_limiter,
    auth_per_ip_limiter,
    reset_all_rate_limiters,
    resolve_client_ip,
    unauth_global_limiter,
    unauth_per_ip_limiter,
)
from app.security import (
    MediaSecurityError,
    create_ssrf_safe_async_client,
    sanitize_thumbnail_url,
    validate_extracted_media_urls,
    validate_url_with_redirects,
    verify_response_peer_ip,
)

REPO_ROOT = Path(__file__).resolve().parent.parent.parent
ENTRYPOINT_SH = REPO_ROOT / "deploy" / "cloud-test" / "entrypoint.sh"
STRONG_TOKEN = "9c4e7a2b8f1d6053e9a2c4b7d8f013572468ace0b1d3f5a7c9e0246813579bdf"


class _DummyRequest:
    def __init__(self, client_host: str, headers: dict[str, str]):
        self.client = type("Client", (), {"host": client_host})()
        self.headers = {k.lower(): v for k, v in headers.items()}


class _DummyStream:
    def __init__(self, server_addr):
        self._server_addr = server_addr

    def get_extra_info(self, name: str):
        if name == "server_addr":
            return self._server_addr
        return None


# ==============================================================================
# P0-1: Authentication Protection Across ALL Token & Cookie Entry Points
# ==============================================================================


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "method,path,kwargs",
    [
        ("GET", "/api/auth/status", {}),
        ("GET", "/api/health", {}),
        ("GET", "/api/providers", {}),
        ("GET", "/api/jobs", {}),
        ("GET", "/api/jobs/nonexistent/download", {}),
        ("POST", "/api/inspect", {"json": {"url": "https://example.com"}}),
        ("POST", "/api/jobs", {"json": {"url": "https://example.com", "export_format": "mp4"}}),
        ("POST", "/api/auth/logout", {}),
    ],
)
async def test_p0_1_wrong_x_nexus_token_rate_limited_on_every_endpoint(
    monkeypatch: pytest.MonkeyPatch,
    method: str,
    path: str,
    kwargs: dict,
):
    monkeypatch.setattr(settings, "access_token", STRONG_TOKEN)
    monkeypatch.setattr(auth_per_ip_limiter, "max_requests", 5)
    monkeypatch.setattr(auth_global_limiter, "max_requests", 7)
    reset_all_rate_limiters()

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:8000") as client:
        statuses = []
        for idx in range(10):
            resp = await client.request(
                method,
                path,
                headers={"X-Nexus-Token": f"wrong-token-{idx:040d}"},
                **kwargs,
            )
            statuses.append(resp.status_code)

        # Must hit 429 after per-IP cap (5), never allowing unlimited wrong-token guesses
        assert statuses.count(429) >= 5, f"{method} {path} returned {statuses}"

        # Oracle-free check: once locked out, even the VALID token must receive 429
        valid_resp = await client.request(
            method,
            path,
            headers={"X-Nexus-Token": STRONG_TOKEN},
            **kwargs,
        )
        assert valid_resp.status_code == 429


@pytest.mark.asyncio
async def test_p0_1_wrong_session_cookie_also_rate_limited_and_blocks_cross_endpoint_bypass(
    monkeypatch: pytest.MonkeyPatch,
):
    monkeypatch.setattr(settings, "access_token", STRONG_TOKEN)
    monkeypatch.setattr(auth_per_ip_limiter, "max_requests", 6)
    monkeypatch.setattr(auth_global_limiter, "max_requests", 6)
    reset_all_rate_limiters()

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:8000") as client:
        # Spread 6 wrong cookie guesses across different endpoints
        endpoints = [
            "/api/auth/status",
            "/api/health",
            "/api/jobs",
            "/api/providers",
            "/api/auth/status",
            "/api/health",
        ]
        for idx, ep in enumerate(endpoints):
            r = await client.get(ep, cookies={SESSION_COOKIE_NAME: f"badmac{idx:058d}"})
            assert r.status_code in {200, 401}

        # 7th attempt on ANY endpoint (even /api/auth/session or /api/jobs with valid cookie) -> 429
        r_jobs = await client.get("/api/jobs", cookies={SESSION_COOKIE_NAME: _compute_session_mac(STRONG_TOKEN)})
        assert r_jobs.status_code == 429
        r_login = await client.post("/api/auth/session", json={"token": STRONG_TOKEN})
        assert r_login.status_code == 429


@pytest.mark.asyncio
async def test_p0_1_legitimate_authenticated_requests_unaffected_and_unauth_flood_capped(
    monkeypatch: pytest.MonkeyPatch,
):
    monkeypatch.setattr(settings, "access_token", STRONG_TOKEN)
    monkeypatch.setattr(auth_per_ip_limiter, "max_requests", 5)
    monkeypatch.setattr(auth_global_limiter, "max_requests", 8)
    monkeypatch.setattr(unauth_per_ip_limiter, "max_requests", 6)
    monkeypatch.setattr(unauth_global_limiter, "max_requests", 10)
    reset_all_rate_limiters()

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:8000") as client:
        # 1. Legitimate authenticated calls (20 requests > auth_per_ip cap of 5) must ALL succeed
        valid_cookie = {SESSION_COOKIE_NAME: _compute_session_mac(STRONG_TOKEN)}
        for _ in range(10):
            assert (await client.get("/api/jobs", headers={"X-Nexus-Token": STRONG_TOKEN})).status_code == 200
            assert (await client.get("/api/auth/status", cookies=valid_cookie)).status_code == 200
            assert (await client.get("/api/health", cookies=valid_cookie)).status_code == 200

        # 2. Unauthenticated credential-less flood on /api/auth/status & /api/jobs hits 429
        unauth_codes = []
        for _ in range(12):
            unauth_codes.append((await client.get("/api/auth/status")).status_code)
        assert unauth_codes.count(429) >= 6


def test_p0_1_resolve_client_ip_blocks_xff_from_direct_public_peer(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(settings, "trust_proxy_headers", True)
    # Direct public internet peers MUST NOT be allowed to spoof X-Forwarded-For
    for direct_ip in ("93.184.216.34", "203.0.113.5"):
        direct_public = _DummyRequest(direct_ip, {"x-forwarded-for": "198.51.100.9"})
        assert resolve_client_ip(direct_public) == direct_ip

    # Private reverse-proxy peer (10.0.0.1) resolves rightmost valid XFF entry
    behind_proxy = _DummyRequest("10.0.0.1", {"x-forwarded-for": "1.2.3.4, 198.51.100.9"})
    assert resolve_client_ip(behind_proxy) == "198.51.100.9"


# ==============================================================================
# P0-2: SSRF Fail-Closed Peer Verification, IP Pinning & Offline FFprobe
# ==============================================================================


def test_p0_2_verify_response_peer_ip_fails_closed_on_missing_stream_or_addr():
    for resp in (
        httpx.Response(200),  # missing network_stream
        httpx.Response(200, extensions={"network_stream": _DummyStream(None)}),
        httpx.Response(200, extensions={"network_stream": _DummyStream(("", 80))}),
    ):
        with pytest.raises(MediaSecurityError) as exc:
            verify_response_peer_ip(resp, allow_loopback=False)
        assert exc.value.code == "SSRF_PEER_UNVERIFIED"
        assert exc.value.status_code == 403


@pytest.mark.asyncio
async def test_p0_2_streaming_head_connection_close_never_fails_open_and_ip_pinning_blocks_rebinding(
    monkeypatch: pytest.MonkeyPatch,
):
    hits: list[tuple[str, str]] = []

    class CloseHandler(http.server.BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def do_HEAD(self):
            hits.append(("HEAD", self.path))
            self.send_response(200)
            self.send_header("Content-Length", "0")
            self.send_header("Connection", "close")
            self.end_headers()

        def do_GET(self):
            hits.append(("GET", self.path))
            self.send_response(200)
            self.send_header("Content-Length", "2")
            self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(b"ok")

        def log_message(self, *args):
            pass

    srv = socketserver.TCPServer(("127.0.0.1", 0), CloseHandler)
    port = srv.server_address[1]
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        # 1. Streaming HEAD against HTTP/1.1 Connection:close keeps server_addr live -> fail-closed blocks loopback
        async with create_ssrf_safe_async_client(
            timeout=httpx.Timeout(5.0),
            allow_loopback=True,
        ) as client:
            async with client.stream("HEAD", f"http://127.0.0.1:{port}/close") as resp:
                with pytest.raises(MediaSecurityError) as exc:
                    verify_response_peer_ip(resp, allow_loopback=False)
                assert exc.value.code == "SSRF_BLOCKED"

        # 2. Simulate DNS rebinding between validate_and_resolve_url (#1) and connect_tcp (#2):
        #    Call #1 returns public IP; Call #2 rebinds to 127.0.0.1 -> connect_tcp MUST block BEFORE any packet!
        hits.clear()
        call_count = 0
        real_getaddrinfo = socket.getaddrinfo

        def rebinding_getaddrinfo(host, p, *args, **kwargs):
            nonlocal call_count
            if host == "rebind.test.invalid":
                call_count += 1
                if call_count == 1:
                    return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", p))]
                return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", p))]
            return real_getaddrinfo(host, p, *args, **kwargs)

        monkeypatch.setattr(socket, "getaddrinfo", rebinding_getaddrinfo)
        with pytest.raises(MediaSecurityError) as exc:
            await validate_url_with_redirects(
                f"http://rebind.test.invalid:{port}/secret",
                allow_loopback=False,
            )
        assert exc.value.code == "SSRF_BLOCKED"
        assert hits == []  # ZERO TCP/HTTP hits reached the rebound local server!
    finally:
        srv.shutdown()
        srv.server_close()


@pytest.mark.asyncio
async def test_p0_2_direct_provider_ffprobe_blocks_302_redirect_and_hls_ssrf(
    monkeypatch: pytest.MonkeyPatch,
):
    hits_internal: list[tuple[str, str]] = []

    class InternalHandler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            hits_internal.append(("GET", self.path))
            self.send_response(200)
            self.send_header("Content-Length", "6")
            self.end_headers()
            self.wfile.write(b"secret")

        def log_message(self, *args):
            pass

    srv_internal = socketserver.TCPServer(("127.0.0.1", 0), InternalHandler)
    port_internal = srv_internal.server_address[1]
    threading.Thread(target=srv_internal.serve_forever, daemon=True).start()

    class AttackerHandler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            if self.path == "/redirect.mp4":
                self.send_response(302)
                self.send_header("Location", "http://169.254.169.254/latest/meta-data/")
                self.end_headers()
                return
            if self.path == "/hls.mp4":
                body = (
                    "#EXTM3U\n#EXT-X-VERSION:3\n#EXT-X-TARGETDURATION:10\n"
                    f"#EXTINF:10.0,\nhttp://127.0.0.1:{port_internal}/seg.ts\n#EXT-X-ENDLIST\n"
                ).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/vnd.apple.mpegurl")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            self.send_response(404)
            self.end_headers()

        def log_message(self, *args):
            pass

    srv_attacker = socketserver.TCPServer(("127.0.0.1", 0), AttackerHandler)
    port_attacker = srv_attacker.server_address[1]
    threading.Thread(target=srv_attacker.serve_forever, daemon=True).start()

    try:
        monkeypatch.setattr(settings, "allow_loopback_for_tests", True)
        provider = DirectMediaProvider()

        # 1. 302 redirect to metadata IP during probe MUST raise SSRF_BLOCKED
        with pytest.raises(MediaSecurityError) as exc:
            await provider._probe_stream(f"http://127.0.0.1:{port_attacker}/redirect.mp4")
        assert exc.value.code == "SSRF_BLOCKED"

        # 2. HLS playlist disguised as .mp4 MUST NOT trigger ffprobe outbound request to internal server
        probe_res = await provider._probe_stream(f"http://127.0.0.1:{port_attacker}/hls.mp4")
        assert probe_res == {}
        assert hits_internal == []
    finally:
        srv_attacker.shutdown()
        srv_attacker.server_close()
        srv_internal.shutdown()
        srv_internal.server_close()


@pytest.mark.asyncio
async def test_p0_2_ffprobe_timeout_kills_subprocess(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    killed = False
    waited = False

    class _HungProc:
        returncode = None

        async def communicate(self):
            await asyncio.sleep(30)
            return b"", b""

        def kill(self):
            nonlocal killed
            killed = True
            self.returncode = -9

        async def wait(self):
            nonlocal waited
            waited = True
            return -9

    async def fake_exec(*args, **kwargs):
        return _HungProc()

    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_exec)
    real_wait_for = asyncio.wait_for

    async def fast_wait_for(coro, timeout):
        return await real_wait_for(coro, timeout=0.05)

    monkeypatch.setattr(asyncio, "wait_for", fast_wait_for)
    provider = DirectMediaProvider()
    res = await provider._probe_local_file(tmp_path / "dummy.mp4")
    assert res == {}
    assert killed is True
    assert waited is True


# ==============================================================================
# P0-3: yt-dlp Egress Proxy & Exhaustive Metadata URL Validation
# ==============================================================================


@pytest.mark.asyncio
async def test_p0_3_ytdlp_egress_proxy_blocks_302_redirect_to_internal_target():
    hits_internal: list[tuple[str, str]] = []

    class InternalHandler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            hits_internal.append(("GET", self.path))
            self.send_response(200)
            self.send_header("Content-Length", "11")
            self.end_headers()
            self.wfile.write(b"SECRET_META")

        def log_message(self, *args):
            pass

    srv_internal = socketserver.TCPServer(("127.0.0.1", 0), InternalHandler)
    port_internal = srv_internal.server_address[1]
    threading.Thread(target=srv_internal.serve_forever, daemon=True).start()

    class PublicMockHandler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(302)
            self.send_header("Location", f"http://127.0.0.1:{port_internal}/latest/meta-data/")
            self.end_headers()

        def log_message(self, *args):
            pass

    srv_public = socketserver.TCPServer(("127.0.0.1", 0), PublicMockHandler)
    port_public = srv_public.server_address[1]
    threading.Thread(target=srv_public.serve_forever, daemon=True).start()

    # Proxy permits only port_public (simulating public internet) and blocks port_internal (simulating 169.254.169.254)
    proxy = SSRFGuardedEgressProxy(
        allow_loopback=True,
        extra_target_validator=lambda _host, port, _ip: port == port_public,
    )
    proxy_url = await proxy.start()
    try:
        cmd = [
            sys.executable,
            "-m",
            "yt_dlp",
            "--ignore-config",
            "--no-cache-dir",
            "--no-exec",
            "--dump-single-json",
            "--no-playlist",
            "--no-warnings",
            "--socket-timeout",
            "5",
            "--proxy",
            proxy_url,
            "--",
            f"http://127.0.0.1:{port_public}/video",
        ]
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env=proxy.build_subprocess_env(proxy_url),
        )
        _, stderr = await asyncio.wait_for(proc.communicate(), timeout=15.0)
        assert proc.returncode != 0
        assert proxy.blocked_requests_count >= 1
        assert hits_internal == []  # ZERO packets reached internal server B despite yt-dlp 302 redirect!
        assert "403" in stderr.decode("utf-8", errors="replace")
    finally:
        await proxy.stop()
        srv_public.shutdown()
        srv_public.server_close()
        srv_internal.shutdown()
        srv_internal.server_close()


@pytest.mark.asyncio
async def test_p0_3_egress_proxy_rejects_unauth_and_internal_connect_and_disallowed_ports():
    proxy = SSRFGuardedEgressProxy(allow_loopback=False)
    proxy_url = await proxy.start()
    port = int(proxy_url.rsplit(":", 1)[1])
    auth_hdr = proxy._expected_auth_header

    async def raw_request(payload: bytes) -> str:
        reader, writer = await asyncio.open_connection("127.0.0.1", port)
        writer.write(payload)
        await writer.drain()
        data = await asyncio.wait_for(reader.read(4096), timeout=5.0)
        writer.close()
        await writer.wait_closed()
        return data.decode("latin-1", errors="replace")

    try:
        # 1. Unauthenticated request -> 407
        r_unauth = await raw_request(b"CONNECT 93.184.216.34:443 HTTP/1.1\r\nHost: 93.184.216.34:443\r\n\r\n")
        assert r_unauth.startswith("HTTP/1.1 407")

        # 2. CONNECT to metadata IP -> 403
        r_meta = await raw_request(
            f"CONNECT 169.254.169.254:80 HTTP/1.1\r\nHost: 169.254.169.254:80\r\nProxy-Authorization: {auth_hdr}\r\n\r\n".encode()
        )
        assert r_meta.startswith("HTTP/1.1 403")
        assert "X-Nexus-SSRF-Blocked: 1" in r_meta

        # 3. CONNECT to loopback -> 403
        r_loop = await raw_request(
            f"CONNECT 127.0.0.1:443 HTTP/1.1\r\nHost: 127.0.0.1:443\r\nProxy-Authorization: {auth_hdr}\r\n\r\n".encode()
        )
        assert r_loop.startswith("HTTP/1.1 403")

        # 4. CONNECT to non-HTTP(S) port (SSH port 22) -> 403
        r_port = await raw_request(
            f"CONNECT 93.184.216.34:22 HTTP/1.1\r\nHost: 93.184.216.34:22\r\nProxy-Authorization: {auth_hdr}\r\n\r\n".encode()
        )
        assert r_port.startswith("HTTP/1.1 403")

        # 5. Plain HTTP to private IP -> 403
        r_priv = await raw_request(
            f"GET http://10.0.0.1/admin HTTP/1.1\r\nHost: 10.0.0.1\r\nProxy-Authorization: {auth_hdr}\r\n\r\n".encode()
        )
        assert r_priv.startswith("HTTP/1.1 403")
    finally:
        await proxy.stop()


def test_p0_3_validate_extracted_media_urls_comprehensive_and_no_cache_bypass():
    malicious_cases = [
        # Format-level manifest_url
        {"formats": [{"url": "https://93.184.216.34/v.mp4", "manifest_url": "http://169.254.169.254/latest/meta-data/"}]},
        # Format-level fragment_base_url
        {"formats": [{"url": "https://93.184.216.34/v.mp4", "fragment_base_url": "http://127.0.0.1:8000/"}]},
        # Format-level fragment explicit url
        {"formats": [{"url": "https://93.184.216.34/v.mp4", "fragments": [{"url": "http://10.0.0.5/seg1.ts"}]}]},
        # Format-level fragment path overriding host
        {
            "formats": [
                {
                    "url": "https://93.184.216.34/v.mp4",
                    "fragment_base_url": "https://93.184.216.34/base/",
                    "fragments": [{"path": "http://169.254.169.254/meta"}],
                }
            ]
        },
        # Subtitles URL
        {"subtitles": {"en": [{"url": "file:///etc/passwd"}]}},
        # Automatic captions URL
        {"automatic_captions": {"ru": [{"url": "http://192.168.1.1/sub.vtt"}]}},
        # Nested playlist entry
        {"entries": [{"url": "http://127.0.0.1:10000/api/health"}]},
        # Cache bypass attempt: valid URL first, then same host with embedded credentials
        {
            "webpage_url": "https://93.184.216.34/ok",
            "formats": [{"url": "https://user:secret@93.184.216.34/with-creds"}],
        },
        # Cache bypass attempt: valid URL first, then same host with CRLF injection
        {
            "webpage_url": "https://93.184.216.34/ok",
            "formats": [{"url": "https://93.184.216.34/bad\r\nX-Test: 1"}],
        },
    ]
    for payload in malicious_cases:
        with pytest.raises(MediaSecurityError) as exc:
            validate_extracted_media_urls(payload, allow_loopback=False)
        assert exc.value.code in {"SSRF_BLOCKED", "UNSUPPORTED_PROTOCOL", "CREDENTIALS_IN_URL", "INVALID_URL"}

    assert sanitize_thumbnail_url("http://169.254.169.254/thumb.jpg") is None
    assert sanitize_thumbnail_url("https://user:pass@93.184.216.34/thumb.jpg") is None
    assert sanitize_thumbnail_url("http://localhost:8000/thumb.jpg") is None


# ==============================================================================
# P0-4: Configuration Validation (Pydantic Bounds + Hardened entrypoint.sh)
# ==============================================================================


@pytest.mark.parametrize(
    "bad_kwargs",
    [
        {"port": 0},
        {"port": 70000},
        {"max_concurrent_jobs": 0},
        {"max_concurrent_jobs": -1},
        {"max_concurrent_jobs": 100},
        {"max_queued_jobs": -1},
        {"max_file_size_bytes": 0},
        {"max_file_size_bytes": -10},
        {"job_ttl_seconds": 0},
        {"job_ttl_seconds": -5},
        {"subprocess_timeout_seconds": 0},
        {"subprocess_timeout_seconds": 99999},
        {"rate_limit_max_keys": 4},
        {"max_file_size_bytes": 50_000_000, "max_total_storage_bytes": 10_000_000},
        {"auth_rate_limit_per_minute": 20, "auth_global_rate_limit_per_minute": 10},
        {"unauth_rate_limit_per_minute": 50, "unauth_global_rate_limit_per_minute": 10},
    ],
)
def test_p0_4_pydantic_settings_rejects_unsafe_values(bad_kwargs: dict):
    with pytest.raises(ValidationError):
        Settings(**bad_kwargs)


@pytest.mark.parametrize(
    "bad_env",
    [
        # 64-bit integer overflow in dash
        {"NEXUS_MEDIA_ACCESS_TOKEN": STRONG_TOKEN, "NEXUS_MEDIA_MAX_FILE_SIZE_BYTES": "999999999999999999999999999"},
        {"NEXUS_MEDIA_ACCESS_TOKEN": STRONG_TOKEN, "NEXUS_MEDIA_MAX_CONCURRENT_JOBS": "999999999999999999999999999"},
        # Leading zero
        {"NEXUS_MEDIA_ACCESS_TOKEN": STRONG_TOKEN, "NEXUS_MEDIA_MAX_FILE_SIZE_BYTES": "000010"},
        # Weak / case-insensitive placeholder / low-entropy / UTF-8 / newline tokens
        {"NEXUS_MEDIA_ACCESS_TOKEN": "change_me_1234567890abcdef1234567890"},
        {"NEXUS_MEDIA_ACCESS_TOKEN": "MySuperSecretPassword1234567890abcdef"},
        {"NEXUS_MEDIA_ACCESS_TOKEN": "a" * 64},
        {"NEXUS_MEDIA_ACCESS_TOKEN": "01" * 32},
        {"NEXUS_MEDIA_ACCESS_TOKEN": "абвгдеёжзийклмнопрстуфхцчшщъыьэюя"},
        {"NEXUS_MEDIA_ACCESS_TOKEN": STRONG_TOKEN[:32] + "\n"},
        # Previously unvalidated security env variables
        {"NEXUS_MEDIA_ACCESS_TOKEN": STRONG_TOKEN, "NEXUS_MEDIA_RATE_LIMIT_PER_MINUTE": "999"},
        {"NEXUS_MEDIA_ACCESS_TOKEN": STRONG_TOKEN, "NEXUS_MEDIA_AUTH_RATE_LIMIT_PER_MINUTE": "999"},
        {"NEXUS_MEDIA_ACCESS_TOKEN": STRONG_TOKEN, "NEXUS_MEDIA_AUTH_GLOBAL_RATE_LIMIT_PER_MINUTE": "999999"},
        {"NEXUS_MEDIA_ACCESS_TOKEN": STRONG_TOKEN, "NEXUS_MEDIA_AUTH_RATE_LIMIT_PER_MINUTE": "15", "NEXUS_MEDIA_AUTH_GLOBAL_RATE_LIMIT_PER_MINUTE": "10"},
        {"NEXUS_MEDIA_ACCESS_TOKEN": STRONG_TOKEN, "NEXUS_MEDIA_UNAUTH_GLOBAL_RATE_LIMIT_PER_MINUTE": "999"},
        {"NEXUS_MEDIA_ACCESS_TOKEN": STRONG_TOKEN, "NEXUS_MEDIA_RATE_LIMIT_MAX_KEYS": "999999"},
        {"NEXUS_MEDIA_ACCESS_TOKEN": STRONG_TOKEN, "NEXUS_MEDIA_SUBPROCESS_TIMEOUT_SECONDS": "0"},
        {"NEXUS_MEDIA_ACCESS_TOKEN": STRONG_TOKEN, "NEXUS_MEDIA_SUBPROCESS_TIMEOUT_SECONDS": "500"},
        {"NEXUS_MEDIA_ACCESS_TOKEN": STRONG_TOKEN, "NEXUS_MEDIA_MAX_QUEUED_JOBS": "10"},
        {"NEXUS_MEDIA_ACCESS_TOKEN": STRONG_TOKEN, "NEXUS_MEDIA_MAX_TOTAL_STORAGE_BYTES": "40000000"},
        {"NEXUS_MEDIA_ACCESS_TOKEN": STRONG_TOKEN, "NEXUS_MEDIA_TRUST_PROXY_HEADERS": "true"},
        {"NEXUS_MEDIA_ACCESS_TOKEN": STRONG_TOKEN, "NEXUS_MEDIA_DISABLE_NETWORK_FFPROBE": "false"},
        {"NEXUS_MEDIA_ACCESS_TOKEN": STRONG_TOKEN, "NEXUS_MEDIA_ENFORCE_YTDLP_EGRESS_PROXY": "false"},
        {"NEXUS_MEDIA_ACCESS_TOKEN": STRONG_TOKEN, "NEXUS_MEDIA_DISABLE_YTDLP_GENERIC_EXTRACTOR": "false"},
        {"NEXUS_MEDIA_ACCESS_TOKEN": STRONG_TOKEN, "NEXUS_MEDIA_DISABLE_DEV_CORS": "false"},
    ],
)
def test_p0_4_entrypoint_rejects_overflow_unvalidated_vars_and_weak_tokens(bad_env: dict, tmp_path: Path):
    env = {
        "PATH": "/usr/bin:/bin",
        "NEXUS_MEDIA_STORAGE_ROOT": str(tmp_path / "jobs"),
        "NEXUS_MEDIA_DATABASE_PATH": str(tmp_path / "db" / "test.db"),
        **bad_env,
    }
    proc = subprocess.run(
        ["/bin/sh", str(ENTRYPOINT_SH)],
        env=env,
        capture_output=True,
        text=True,
        timeout=5,
    )
    assert proc.returncode != 0
    assert "FATAL:" in proc.stderr


def test_p0_4_entrypoint_accepts_hardened_valid_configuration(tmp_path: Path):
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    fake_python = fake_bin / "python"
    fake_python.write_text("#!/bin/sh\necho GATE_PASSED\nexit 0\n")
    fake_python.chmod(0o755)

    env = {
        "PATH": f"{fake_bin}:/usr/bin:/bin",
        "NEXUS_MEDIA_ACCESS_TOKEN": STRONG_TOKEN,
        "NEXUS_MEDIA_STORAGE_ROOT": str(tmp_path / "jobs"),
        "NEXUS_MEDIA_DATABASE_PATH": str(tmp_path / "db" / "test.db"),
    }
    proc = subprocess.run(
        ["/bin/sh", str(ENTRYPOINT_SH)],
        env=env,
        capture_output=True,
        text=True,
        timeout=5,
    )
    assert proc.returncode == 0
    assert "GATE_PASSED" in proc.stdout
    assert STRONG_TOKEN not in proc.stdout
    assert STRONG_TOKEN not in proc.stderr


# ==============================================================================
# P0-5: Concurrency-Safe Storage Accounting, Queue Cap, Size Caps & Resilient Cleanup
# ==============================================================================


@pytest.mark.asyncio
async def test_p0_5_storage_reservation_accounts_for_queued_active_peak_and_protects_active_jobs(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
):
    sdir = tmp_path / "tmp_jobs"
    sdir.mkdir(exist_ok=True)
    monkeypatch.setattr(settings, "storage_root", sdir)
    monkeypatch.setattr(settings, "max_file_size_bytes", 25 * 1024)
    monkeypatch.setattr(settings, "max_total_storage_bytes", 100 * 1024)
    monkeypatch.setattr(settings, "max_concurrent_jobs", 1)
    monkeypatch.setattr(settings, "max_queued_jobs", 1)

    mgr = JobManager(db_path=tmp_path / "p05.db")
    # Seed 3 completed jobs of 25 KB each = 75 KB
    for i in range(3):
        jd = sdir / f"done{i}"
        jd.mkdir()
        fp = jd / "v.mp4"
        fp.write_bytes(b"x" * (25 * 1024))
        mgr._jobs[f"done{i}"] = JobRecord(
            job_id=f"done{i}",
            url="https://example.com/v.mp4",
            title=f"Done {i}",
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
            job_dir=jd,
            status=JobStatus.COMPLETED,
            output_path=fp,
            file_available=True,
        )

    # Block background execution so jobs stay pending while we inspect atomic reservations
    gate = asyncio.Event()

    async def fake_execute(record, **_kwargs):
        record.status = JobStatus.DOWNLOADING
        await gate.wait()

    monkeypatch.setattr(mgr, "_execute_job", fake_execute)

    inspect_info = MediaInspectResponse(
        url="https://example.com/new.mp4",
        title="New Video",
        source_id="direct",
        source_name="Direct",
        media_type=MediaType.VIDEO,
        export_options=[],
    )
    req = CreateJobRequest(url="https://example.com/new.mp4", export_format=ExportFormat.MP4)

    # 1. Job 1 (direct MP4 -> 2x peak = 50 KB) evicts 1 completed job (75 -> 50 KB); committed = 100 KB
    j1 = mgr.reserve_and_create_job(inspect_info, req, None, False, None)
    assert j1.reserved_bytes == 50 * 1024
    assert not (sdir / "done0").exists()
    assert mgr.get_committed_storage_bytes() == 100 * 1024

    # Let j1 transition to DOWNLOADING
    await asyncio.sleep(0.01)
    assert j1.status == JobStatus.DOWNLOADING

    # 2. Job 2 (queued behind running j1 -> 1x = 25 KB) evicts done1; committed = 25 + 50 + 25 = 100 KB
    j2 = mgr.reserve_and_create_job(inspect_info, req, None, False, None)
    assert j2.reserved_bytes == 25 * 1024
    assert not (sdir / "done1").exists()
    assert mgr.get_committed_storage_bytes() == 100 * 1024

    # 3. Job 3 MUST be rejected by queue depth limit (max_concurrent=1 + max_queued=1)
    with pytest.raises(JobQueueFullError):
        mgr.reserve_and_create_job(inspect_info, req, None, False, None)

    # 4. Forced cleanup & budget enforcement MUST NEVER delete active jobs j1 or j2
    mgr.cleanup_expired_jobs(force_all_finished=True)
    assert j1.job_dir.exists()
    assert j2.job_dir.exists()

    gate.set()
    for j in (j1, j2):
        if j.task:
            await j.task


@pytest.mark.asyncio
async def test_p0_5_active_download_protected_from_eviction_and_deleted_file_returns_410(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
):
    sdir = tmp_path / "tmp_jobs"
    sdir.mkdir(exist_ok=True)
    monkeypatch.setattr(settings, "storage_root", sdir)
    monkeypatch.setattr(settings, "max_total_storage_bytes", 1024)
    monkeypatch.setattr(settings, "access_token", "")

    jd = sdir / "activedl01"
    jd.mkdir()
    fp = jd / "clip.mp4"
    fp.write_bytes(b"0" * 900)

    rec = JobRecord(
        job_id="activedl01",
        url="https://example.com/clip.mp4",
        title="Clip",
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
        job_dir=jd,
        status=JobStatus.COMPLETED,
        output_path=fp,
        filename="clip.mp4",
        output_ext="mp4",
        file_available=True,
    )
    job_manager._jobs[rec.job_id] = rec

    try:
        # While active download is in flight, storage budget eviction MUST skip activedl01
        job_manager.begin_download(rec.job_id)
        within = job_manager.enforce_storage_budget(reserve_bytes=500)
        assert within is False
        assert fp.exists()
        job_manager.end_download(rec.job_id)

        # Simulate concurrent deletion right before download -> HTTP 410 (never 500) and counter restored to 0
        fp.unlink()
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:8000") as client:
            resp = await client.get(f"/api/jobs/{rec.job_id}/download")
            assert resp.status_code == 410
            assert resp.json()["detail"]["code"] == "FILE_EXPIRED"
            assert job_manager.active_download_count(rec.job_id) == 0
    finally:
        job_manager._jobs.pop(rec.job_id, None)


@pytest.mark.asyncio
async def test_p0_5_periodic_cleanup_loop_continues_after_transient_error(monkeypatch: pytest.MonkeyPatch):
    calls = 0

    def flaky_cleanup(force_all_finished: bool = False):
        nonlocal calls
        calls += 1
        if calls == 1:
            raise OSError("Simulated transient filesystem race")
        return None

    monkeypatch.setattr(job_manager, "cleanup_expired_jobs", flaky_cleanup)
    task = asyncio.create_task(_periodic_cleanup_loop(interval_seconds=0.01))
    try:
        await asyncio.sleep(0.06)
        assert calls >= 2
        assert not task.done()
    finally:
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass


@pytest.mark.asyncio
async def test_p0_5_ytdlp_workspace_quota_aborts_runaway_stream(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
):
    monkeypatch.setattr(settings, "max_file_size_bytes", 1024)
    monkeypatch.setattr(settings, "enforce_ytdlp_egress_proxy", False)
    job_dir = tmp_path / "runaway_job"
    job_dir.mkdir()

    # Fake yt-dlp subprocess that writes > max_workspace_bytes (4 MiB + 1 KB) and sleeps
    writer_script = (
        "import pathlib, time; "
        f"p = pathlib.Path({str(job_dir / 'source_stream.part')!r}); "
        "p.write_bytes(b'x' * (5 * 1024 * 1024)); "
        "time.sleep(10)"
    )

    real_exec = asyncio.create_subprocess_exec

    async def fake_ytdlp_exec(*_args, **kwargs):
        return await real_exec(sys.executable, "-c", writer_script, **kwargs)

    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_ytdlp_exec)

    with pytest.raises(MediaProcessingError) as exc:
        await _run_ytdlp_download(
            url="https://example.com/hls.m3u8",
            format_selector="best",
            job_dir=job_dir,
            on_progress=lambda _u: None,
            register_process=lambda _p: None,
        )
    assert exc.value.code == "LIMIT_EXCEEDED"
