import asyncio
import base64
import hmac
import logging
import os
import secrets
from typing import Callable, Optional
from urllib.parse import urlparse

from app.config import settings
from app.security import MediaSecurityError, resolve_and_verify_host

logger = logging.getLogger("nexus_media.egress_proxy")

ALLOWED_PUBLIC_PORTS = {80, 443}
MAX_HEADER_BYTES = 65536
PROXY_IO_TIMEOUT = 25.0


class SSRFGuardedEgressProxy:
    """
    In-process loopback HTTP + HTTPS CONNECT egress proxy for external subprocesses (yt-dlp).

    Security properties:
    - Listens strictly on 127.0.0.1:<ephemeral_port>.
    - Requires a random per-process Basic Proxy-Authorization secret (never logged).
    - Validates EVERY outbound HTTP request AND HTTPS CONNECT target (including every redirect
      hop followed by yt-dlp or child ffmpeg!) against SSRF host/IP policies.
    - Resolves DNS once and connects directly to the verified IP (connect-time IP pinning),
      preventing DNS rebinding between resolution and socket connect.
    - Restricts ports to {80, 443} when allow_loopback is False (preventing arbitrary port
      tunneling via CONNECT).
    - Strips Proxy-Authorization and Proxy-Connection headers before forwarding upstream.
    """

    def __init__(
        self,
        *,
        allow_loopback: Optional[bool] = None,
        extra_target_validator: Optional[Callable[[str, int, str], bool]] = None,
    ) -> None:
        self._allow_loopback = allow_loopback
        self._extra_target_validator = extra_target_validator
        self._secret = secrets.token_hex(24)
        self._expected_auth_header = (
            "Basic "
            + base64.b64encode(f"nexus:{self._secret}".encode("ascii")).decode("ascii")
        )
        self._server: Optional[asyncio.AbstractServer] = None
        self._port: Optional[int] = None
        self._lock = asyncio.Lock()
        self.blocked_requests_count: int = 0

    @property
    def is_running(self) -> bool:
        return self._server is not None and self._port is not None

    @property
    def proxy_url(self) -> str:
        if not self.is_running or self._port is None:
            raise RuntimeError("SSRFGuardedEgressProxy is not running")
        return f"http://nexus:{self._secret}@127.0.0.1:{self._port}"

    async def start(self) -> str:
        async with self._lock:
            if self._server is not None and self._port is not None:
                return self.proxy_url
            self._server = await asyncio.start_server(
                self._handle_client,
                host="127.0.0.1",
                port=0,
            )
            sock = self._server.sockets[0]
            self._port = int(sock.getsockname()[1])
            logger.info("Started SSRF-guarded yt-dlp egress proxy on 127.0.0.1:%d", self._port)
            return self.proxy_url

    async def stop(self) -> None:
        async with self._lock:
            if self._server is not None:
                self._server.close()
                try:
                    await self._server.wait_closed()
                except Exception:
                    pass
                self._server = None
                self._port = None

    def build_subprocess_env(self, proxy_url: str) -> dict[str, str]:
        """Build a clean subprocess environment routing ALL HTTP/HTTPS traffic through this proxy."""
        env = dict(os.environ)
        env["HTTP_PROXY"] = proxy_url
        env["HTTPS_PROXY"] = proxy_url
        env["http_proxy"] = proxy_url
        env["https_proxy"] = proxy_url
        env["ALL_PROXY"] = proxy_url
        env["all_proxy"] = proxy_url
        env["NO_PROXY"] = ""
        env["no_proxy"] = ""
        return env

    def _effective_allow_loopback(self) -> bool:
        if self._allow_loopback is not None:
            return self._allow_loopback
        return settings.allow_loopback_for_tests

    def _resolve_pinned_target(self, host: str, port: int) -> list[str]:
        allow_loopback = self._effective_allow_loopback()
        if port < 1 or port > 65535:
            raise MediaSecurityError("SSRF_BLOCKED", "Invalid target port.", status_code=403)
        if not allow_loopback and port not in ALLOWED_PUBLIC_PORTS:
            raise MediaSecurityError(
                "SSRF_BLOCKED",
                f"Target port {port} blocked by egress proxy policy.",
                status_code=403,
            )
        verified_ips = resolve_and_verify_host(host, port, allow_loopback=allow_loopback)
        if self._extra_target_validator is not None:
            for ip in verified_ips:
                if not self._extra_target_validator(host, port, ip):
                    raise MediaSecurityError(
                        "SSRF_BLOCKED",
                        "Target rejected by egress proxy validator.",
                        status_code=403,
                    )
        return verified_ips

    async def _send_simple_response(
        self,
        writer: asyncio.StreamWriter,
        status_line: str,
        body: str,
        extra_headers: Optional[list[str]] = None,
    ) -> None:
        body_bytes = body.encode("utf-8")
        headers = [
            f"HTTP/1.1 {status_line}",
            "Content-Type: text/plain; charset=utf-8",
            f"Content-Length: {len(body_bytes)}",
            "Connection: close",
        ]
        if extra_headers:
            headers.extend(extra_headers)
        raw = ("\r\n".join(headers) + "\r\n\r\n").encode("ascii") + body_bytes
        writer.write(raw)
        await writer.drain()

    async def _read_header_block(self, reader: asyncio.StreamReader) -> bytes:
        buf = bytearray()
        while b"\r\n\r\n" not in buf:
            chunk = await asyncio.wait_for(reader.read(4096), timeout=PROXY_IO_TIMEOUT)
            if not chunk:
                break
            buf.extend(chunk)
            if len(buf) > MAX_HEADER_BYTES:
                raise ValueError("Header block too large")
        return bytes(buf)

    def _check_proxy_auth(self, header_lines: list[str]) -> bool:
        for line in header_lines:
            if ":" not in line:
                continue
            k, v = line.split(":", 1)
            if k.strip().lower() == "proxy-authorization":
                return hmac.compare_digest(v.strip(), self._expected_auth_header)
        return False

    async def _open_pinned_connection(
        self,
        verified_ips: list[str],
        port: int,
    ) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
        last_exc: Optional[Exception] = None
        for ip in verified_ips:
            try:
                return await asyncio.wait_for(
                    asyncio.open_connection(ip, port),
                    timeout=10.0,
                )
            except Exception as exc:
                last_exc = exc
                continue
        if last_exc is not None:
            raise last_exc
        raise OSError("Unable to connect to verified upstream IP")

    async def _relay(
        self,
        src: asyncio.StreamReader,
        dst: asyncio.StreamWriter,
    ) -> None:
        try:
            while True:
                data = await asyncio.wait_for(src.read(65536), timeout=60.0)
                if not data:
                    break
                dst.write(data)
                await dst.drain()
        except Exception:
            pass
        finally:
            try:
                if dst.can_write_eof():
                    dst.write_eof()
            except Exception:
                pass

    async def _handle_connect(
        self,
        target: str,
        client_reader: asyncio.StreamReader,
        client_writer: asyncio.StreamWriter,
        leftover: bytes,
    ) -> None:
        if target.startswith("["):
            if "]:" not in target:
                await self._send_simple_response(client_writer, "400 Bad Request", "Invalid CONNECT target")
                return
            host, port_str = target[1:].rsplit("]:", 1)
        elif ":" in target:
            host, port_str = target.rsplit(":", 1)
        else:
            host, port_str = target, "443"

        if not port_str.isdigit():
            await self._send_simple_response(client_writer, "400 Bad Request", "Invalid CONNECT port")
            return
        port = int(port_str)

        try:
            verified_ips = self._resolve_pinned_target(host, port)
        except MediaSecurityError as exc:
            self.blocked_requests_count += 1
            logger.warning("Egress proxy blocked CONNECT %s:%d (%s)", host, port, exc.code)
            await self._send_simple_response(
                client_writer,
                "403 Forbidden",
                f"SSRF blocked: {exc.code}",
                extra_headers=["X-Nexus-SSRF-Blocked: 1"],
            )
            return

        try:
            up_reader, up_writer = await self._open_pinned_connection(verified_ips, port)
        except Exception:
            await self._send_simple_response(client_writer, "502 Bad Gateway", "Upstream connection failed")
            return

        try:
            client_writer.write(b"HTTP/1.1 200 Connection Established\r\n\r\n")
            await client_writer.drain()
            if leftover:
                up_writer.write(leftover)
                await up_writer.drain()
            t1 = asyncio.create_task(self._relay(client_reader, up_writer))
            t2 = asyncio.create_task(self._relay(up_reader, client_writer))
            await asyncio.gather(t1, t2, return_exceptions=True)
        finally:
            up_writer.close()
            try:
                await up_writer.wait_closed()
            except Exception:
                pass

    async def _handle_http_forward(
        self,
        method: str,
        target: str,
        version: str,
        header_lines: list[str],
        client_reader: asyncio.StreamReader,
        client_writer: asyncio.StreamWriter,
        leftover: bytes,
    ) -> None:
        parsed = urlparse(target)
        scheme = (parsed.scheme or "").lower()
        if scheme != "http" or not parsed.hostname:
            self.blocked_requests_count += 1
            await self._send_simple_response(
                client_writer,
                "403 Forbidden",
                "Only HTTP proxy requests and HTTPS CONNECT are allowed",
                extra_headers=["X-Nexus-SSRF-Blocked: 1"],
            )
            return
        if parsed.username or parsed.password:
            self.blocked_requests_count += 1
            await self._send_simple_response(
                client_writer,
                "403 Forbidden",
                "Credentials in URL are forbidden",
                extra_headers=["X-Nexus-SSRF-Blocked: 1"],
            )
            return

        host = parsed.hostname
        try:
            port = parsed.port or 80
        except ValueError:
            await self._send_simple_response(client_writer, "400 Bad Request", "Invalid port")
            return

        try:
            verified_ips = self._resolve_pinned_target(host, port)
        except MediaSecurityError as exc:
            self.blocked_requests_count += 1
            logger.warning("Egress proxy blocked HTTP %s %s:%d (%s)", method, host, port, exc.code)
            await self._send_simple_response(
                client_writer,
                "403 Forbidden",
                f"SSRF blocked: {exc.code}",
                extra_headers=["X-Nexus-SSRF-Blocked: 1"],
            )
            return

        try:
            up_reader, up_writer = await self._open_pinned_connection(verified_ips, port)
        except Exception:
            await self._send_simple_response(client_writer, "502 Bad Gateway", "Upstream connection failed")
            return

        try:
            path = parsed.path or "/"
            if parsed.query:
                path = f"{path}?{parsed.query}"

            filtered_headers: list[str] = []
            has_host = False
            content_length = 0
            for line in header_lines:
                if ":" not in line:
                    continue
                k, v = line.split(":", 1)
                kl = k.strip().lower()
                if kl in {"proxy-authorization", "proxy-connection", "connection"}:
                    continue
                if kl == "host":
                    has_host = True
                if kl == "content-length" and v.strip().isdigit():
                    content_length = int(v.strip())
                filtered_headers.append(f"{k.strip()}: {v.strip()}")
            if not has_host:
                host_hdr = host if port == 80 else f"{host}:{port}"
                filtered_headers.append(f"Host: {host_hdr}")
            filtered_headers.append("Connection: close")

            req_head = (
                f"{method} {path} {version}\r\n"
                + "\r\n".join(filtered_headers)
                + "\r\n\r\n"
            ).encode("latin-1", errors="replace")
            up_writer.write(req_head)
            if leftover:
                up_writer.write(leftover)
            await up_writer.drain()

            remaining = max(0, content_length - len(leftover))
            while remaining > 0:
                chunk = await asyncio.wait_for(
                    client_reader.read(min(65536, remaining)),
                    timeout=PROXY_IO_TIMEOUT,
                )
                if not chunk:
                    break
                up_writer.write(chunk)
                await up_writer.drain()
                remaining -= len(chunk)

            await self._relay(up_reader, client_writer)
        finally:
            up_writer.close()
            try:
                await up_writer.wait_closed()
            except Exception:
                pass

    async def _handle_client(
        self,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
    ) -> None:
        try:
            raw = await self._read_header_block(reader)
            if not raw or b"\r\n\r\n" not in raw:
                return
            head_bytes, leftover = raw.split(b"\r\n\r\n", 1)
            lines = head_bytes.decode("latin-1", errors="replace").split("\r\n")
            if not lines or not lines[0]:
                return
            parts = lines[0].split(" ", 2)
            if len(parts) != 3:
                await self._send_simple_response(writer, "400 Bad Request", "Malformed request line")
                return
            method, target, version = parts
            header_lines = lines[1:]

            if not self._check_proxy_auth(header_lines):
                await self._send_simple_response(
                    writer,
                    "407 Proxy Authentication Required",
                    "Proxy authentication required",
                    extra_headers=['Proxy-Authenticate: Basic realm="NEXUS-Egress"'],
                )
                return

            if method.upper() == "CONNECT":
                await self._handle_connect(target, reader, writer, leftover)
            else:
                await self._handle_http_forward(
                    method.upper(),
                    target,
                    version,
                    header_lines,
                    reader,
                    writer,
                    leftover,
                )
        except Exception:
            pass
        finally:
            writer.close()
            try:
                await writer.wait_closed()
            except Exception:
                pass


ytdlp_egress_proxy = SSRFGuardedEgressProxy()
