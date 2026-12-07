import ipaddress
import logging
import re
import socket
import typing
from typing import Optional, Set
from urllib.parse import ParseResult, parse_qsl, urlencode, urljoin, urlparse, urlunparse

import httpcore
import httpx

from app.config import settings

logger = logging.getLogger("nexus_media.security")

SENSITIVE_QUERY_KEYS: Set[str] = {
    "token",
    "access_token",
    "auth",
    "key",
    "api_key",
    "apikey",
    "password",
    "passwd",
    "secret",
    "sig",
    "signature",
    "cookie",
    "session",
    "sessionid",
    "jwt",
}

BLOCKED_HOSTNAMES: Set[str] = {
    "localhost",
    "localhost.localdomain",
    "ip6-localhost",
    "ip6-loopback",
    "metadata",
    "metadata.google.internal",
    "instance-data",
    "0.0.0.0",
}

BLOCKED_HOST_SUFFIXES = (
    ".local",
    ".internal",
    ".localhost",
    ".home.arpa",
    ".lan",
    ".corp",
)

CGNAT_NETWORK = ipaddress.ip_network("100.64.0.0/10")
BENCHMARK_NETWORK = ipaddress.ip_network("198.18.0.0/15")


class MediaSecurityError(Exception):
    """Raised when a URL or request violates SSRF or security policies."""

    def __init__(self, code: str, message: str, status_code: int = 400) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.status_code = status_code


def sanitize_url_for_log(raw_url: str) -> str:
    """Mask sensitive query parameters and strip credentials before logging."""
    try:
        parsed = urlparse(raw_url.strip())
        netloc = parsed.hostname or ""
        if parsed.port:
            netloc = f"{netloc}:{parsed.port}"
        query_pairs = parse_qsl(parsed.query, keep_blank_values=True)
        masked_pairs = [
            (k, "***" if k.lower() in SENSITIVE_QUERY_KEYS else v)
            for k, v in query_pairs
        ]
        return urlunparse(
            (
                parsed.scheme,
                netloc,
                parsed.path,
                parsed.params,
                urlencode(masked_pairs),
                "",
            )
        )
    except Exception:
        return "<invalid-url>"


WINDOWS_RESERVED_NAMES: Set[str] = {
    "con", "prn", "aux", "nul",
    *(f"com{i}" for i in range(1, 10)),
    *(f"lpt{i}" for i in range(1, 10)),
}


def sanitize_filename(name: str, default: str = "nexus-media") -> str:
    """Create a safe filename preserving Cyrillic and Latin characters without traversal."""
    cleaned = re.sub(r"[\x00-\x1f\x7f/\\:*?\"<>|;]+", " ", name or "").strip()
    cleaned = re.sub(r"\s+", " ", cleaned).strip(". ")
    if not cleaned or cleaned in {".", ".."} or cleaned.lower() in WINDOWS_RESERVED_NAMES:
        return default
    return cleaned[:140]


def _check_single_ip(
    ip_obj: ipaddress.IPv4Address | ipaddress.IPv6Address,
    allow_loopback: bool = False,
) -> bool:
    """Return True if the IP address is blocked by SSRF policy."""
    if isinstance(ip_obj, ipaddress.IPv6Address) and ip_obj.ipv4_mapped:
        ip_obj = ip_obj.ipv4_mapped

    if ip_obj.is_loopback:
        return not allow_loopback

    if (
        ip_obj.is_private
        or ip_obj.is_link_local
        or ip_obj.is_multicast
        or ip_obj.is_unspecified
        or ip_obj.is_reserved
    ):
        return True

    if isinstance(ip_obj, ipaddress.IPv4Address):
        if ip_obj in CGNAT_NETWORK or ip_obj in BENCHMARK_NETWORK:
            return True

    return False


def is_ip_blocked(ip_str: str, allow_loopback: bool = False) -> bool:
    """Return True if ip_str is not a safe public IP address."""
    try:
        ip_obj = ipaddress.ip_address(ip_str)
    except ValueError:
        return True
    return _check_single_ip(ip_obj, allow_loopback=allow_loopback)


def _validate_hostname_policy(hostname: str, allow_loopback: bool) -> None:
    """Validate hostname against blocked local names/suffixes and literal IP ranges."""
    clean_host = hostname.lower().strip(".")
    if not clean_host:
        raise MediaSecurityError("INVALID_HOST", "В ссылке отсутствует корректное имя хоста.")

    is_local_hostname = clean_host in BLOCKED_HOSTNAMES or clean_host.endswith(BLOCKED_HOST_SUFFIXES)
    if is_local_hostname:
        if not (allow_loopback and clean_host in {"localhost", "127.0.0.1"}):
            raise MediaSecurityError(
                "SSRF_BLOCKED",
                "Доступ к локальным узлам и внутренним сетевым адресам заблокирован.",
                status_code=403,
            )

    try:
        literal_ip = ipaddress.ip_address(clean_host)
        if _check_single_ip(literal_ip, allow_loopback=allow_loopback):
            raise MediaSecurityError(
                "SSRF_BLOCKED",
                "Доступ к внутренним, частным и зарезервированным IP-адресам запрещён.",
                status_code=403,
            )
    except ValueError:
        pass


def _validate_url_syntax(
    raw_url: str,
    allow_loopback: bool,
) -> tuple[ParseResult, str, str, int]:
    """Validate URL syntax, length, control characters, scheme, credentials, and host policy."""
    if not raw_url or not isinstance(raw_url, str):
        raise MediaSecurityError("INVALID_URL", "Введите корректную ссылку на медиафайл.")

    cleaned = raw_url.strip()
    if len(cleaned) > 2048:
        raise MediaSecurityError("URL_TOO_LONG", "Ссылка превышает допустимую длину (2048 символов).")

    if any(ch in cleaned for ch in ("\r", "\n", "\t", "\x00")):
        raise MediaSecurityError("INVALID_URL", "Ссылка содержит недопустимые управляющие символы.")

    parsed = urlparse(cleaned)
    scheme = (parsed.scheme or "").lower()
    if scheme not in {"http", "https"}:
        raise MediaSecurityError(
            "UNSUPPORTED_PROTOCOL",
            "Поддерживаются только протоколы HTTP и HTTPS.",
        )

    if parsed.username or parsed.password:
        raise MediaSecurityError(
            "CREDENTIALS_IN_URL",
            "Ссылки со встроенными логинами или паролями запрещены политикой безопасности.",
        )

    hostname = (parsed.hostname or "").lower().strip(".")
    _validate_hostname_policy(hostname, allow_loopback=allow_loopback)

    try:
        port = parsed.port or (443 if scheme == "https" else 80)
    except ValueError as exc:
        raise MediaSecurityError("INVALID_URL", "В ссылке указан некорректный номер порта.") from exc

    return parsed, scheme, hostname, port


def resolve_and_verify_host(
    hostname: str,
    port: int,
    allow_loopback: Optional[bool] = None,
) -> list[str]:
    """
    Resolve hostname via DNS and verify EVERY returned IP address against SSRF policy.
    Returns ordered list of verified IP strings suitable for connect-time IP pinning.
    """
    if allow_loopback is None:
        allow_loopback = settings.allow_loopback_for_tests

    _validate_hostname_policy(hostname, allow_loopback=allow_loopback)

    try:
        addr_info = socket.getaddrinfo(hostname, port, type=socket.SOCK_STREAM)
    except socket.gaierror as exc:
        raise MediaSecurityError(
            "DNS_RESOLUTION_FAILED",
            f"Не удалось разрешить доменное имя «{hostname}». Проверьте ссылку и подключение.",
            status_code=400,
        ) from exc

    if not addr_info:
        raise MediaSecurityError(
            "DNS_RESOLUTION_FAILED",
            f"Домен «{hostname}» не вернул ни одного IP-адреса.",
            status_code=400,
        )

    verified_ips: list[str] = []
    for _family, _, _, _, sockaddr in addr_info:
        ip_str = sockaddr[0]
        if is_ip_blocked(ip_str, allow_loopback=allow_loopback):
            raise MediaSecurityError(
                "SSRF_BLOCKED",
                "Домен указывает на внутренний или защищённый сетевой адрес (защита от SSRF).",
                status_code=403,
            )
        if ip_str not in verified_ips:
            verified_ips.append(ip_str)

    if not verified_ips:
        raise MediaSecurityError(
            "DNS_RESOLUTION_FAILED",
            f"Домен «{hostname}» не вернул ни одного допустимого IP-адреса.",
            status_code=400,
        )
    return verified_ips


def validate_and_resolve_url(
    raw_url: str,
    allow_loopback: Optional[bool] = None,
) -> str:
    """Validate URL format, protocol, hostname, and DNS resolution against SSRF."""
    if allow_loopback is None:
        allow_loopback = settings.allow_loopback_for_tests

    parsed, scheme, hostname, port = _validate_url_syntax(raw_url, allow_loopback=allow_loopback)
    resolve_and_verify_host(hostname, port, allow_loopback=allow_loopback)

    return urlunparse(
        (
            scheme,
            parsed.netloc,
            parsed.path or "/",
            parsed.params,
            parsed.query,
            "",
        )
    )


class SSRFProtectedNetworkBackend(httpcore.AnyIOBackend):
    """
    Connect-time IP-pinning network backend for httpcore/httpx.
    Resolves DNS and validates ALL returned IPs BEFORE opening any TCP socket, then dials
    the verified IP directly while preserving original hostname for TLS SNI and HTTP Host.
    Eliminates the TOCTOU DNS-rebinding window for httpx connections.
    """

    def __init__(self, allow_loopback: Optional[bool] = None) -> None:
        super().__init__()
        self._allow_loopback = allow_loopback

    async def connect_tcp(
        self,
        host: str,
        port: int,
        timeout: float | None = None,
        local_address: str | None = None,
        socket_options: typing.Iterable[typing.Any] | None = None,
    ) -> httpcore.AsyncNetworkStream:
        allow_loopback = (
            settings.allow_loopback_for_tests
            if self._allow_loopback is None
            else self._allow_loopback
        )
        verified_ips = resolve_and_verify_host(host, port, allow_loopback=allow_loopback)

        last_exc: Optional[Exception] = None
        for pinned_ip in verified_ips:
            try:
                return await super().connect_tcp(
                    pinned_ip,
                    port,
                    timeout=timeout,
                    local_address=local_address,
                    socket_options=socket_options,
                )
            except (httpcore.ConnectError, httpcore.ConnectTimeout, OSError) as exc:
                last_exc = exc
                continue
        if last_exc is not None:
            raise last_exc
        raise httpcore.ConnectError(f"Unable to connect to verified IP for {host}")


class SSRFProtectedAsyncTransport(httpx.AsyncHTTPTransport):
    """httpx AsyncHTTPTransport backed by SSRFProtectedNetworkBackend with trust_env=False."""

    def __init__(self, allow_loopback: Optional[bool] = None) -> None:
        super().__init__(trust_env=False)
        ssl_context = httpx.create_ssl_context(verify=True, trust_env=False)
        self._pool = httpcore.AsyncConnectionPool(
            ssl_context=ssl_context,
            network_backend=SSRFProtectedNetworkBackend(allow_loopback=allow_loopback),
        )


def create_ssrf_safe_async_client(
    *,
    timeout: httpx.Timeout,
    headers: Optional[dict[str, str]] = None,
    allow_loopback: Optional[bool] = None,
) -> httpx.AsyncClient:
    """Create an httpx.AsyncClient with connect-time IP pinning, follow_redirects=False, and trust_env=False."""
    return httpx.AsyncClient(
        follow_redirects=False,
        timeout=timeout,
        headers=headers,
        transport=SSRFProtectedAsyncTransport(allow_loopback=allow_loopback),
        trust_env=False,
    )


def _extract_security_error(exc: BaseException) -> Optional[MediaSecurityError]:
    """Unwrap MediaSecurityError if wrapped by httpx/httpcore exception chaining."""
    cur: Optional[BaseException] = exc
    seen: set[int] = set()
    while cur is not None and id(cur) not in seen:
        seen.add(id(cur))
        if isinstance(cur, MediaSecurityError):
            return cur
        cur = cur.__cause__ or cur.__context__
    return None


def verify_response_peer_ip(
    response: httpx.Response,
    allow_loopback: Optional[bool] = None,
) -> None:
    """
    Fail-closed post-connect defense-in-depth check for httpx responses:
    inspects the actual connected socket peer IP and REJECTS the response if the
    connected peer cannot be determined (missing stream/server_addr) OR resolves
    to a blocked IP range.
    """
    if allow_loopback is None:
        allow_loopback = settings.allow_loopback_for_tests
    network_stream = response.extensions.get("network_stream")
    if network_stream is None:
        raise MediaSecurityError(
            "SSRF_PEER_UNVERIFIED",
            "Не удалось подтвердить сетевой поток удалённого узла (fail-closed защита от SSRF).",
            status_code=403,
        )
    server_addr = network_stream.get_extra_info("server_addr")
    if not server_addr:
        raise MediaSecurityError(
            "SSRF_PEER_UNVERIFIED",
            "Не удалось определить IP-адрес удалённого узла для проверки SSRF (fail-closed).",
            status_code=403,
        )
    peer_ip = server_addr[0] if isinstance(server_addr, (tuple, list)) else str(server_addr)
    if not peer_ip:
        raise MediaSecurityError(
            "SSRF_PEER_UNVERIFIED",
            "Пустой IP-адрес удалённого узла (fail-closed защита от SSRF).",
            status_code=403,
        )
    if is_ip_blocked(peer_ip, allow_loopback=allow_loopback):
        raise MediaSecurityError(
            "SSRF_BLOCKED",
            "Соединение установлено с запрещённым внутренним IP-адресом (защита от DNS rebinding / SSRF).",
            status_code=403,
        )


async def validate_url_with_redirects(
    raw_url: str,
    max_redirects: int = 5,
    allow_loopback: Optional[bool] = None,
    timeout: float = 6.0,
) -> tuple[str, Optional[httpx.Headers]]:
    """
    Validate URL and manually inspect redirect chain using connect-time IP pinning
    and streaming HEAD/GET (so network_stream remains live for fail-closed peer-IP
    verification even on HTTP/1.0 or Connection: close responses).
    Returns (final_validated_url, response_headers_if_reachable).
    """
    current_url = validate_and_resolve_url(raw_url, allow_loopback=allow_loopback)
    headers = {
        "User-Agent": "NEXUS-Media/0.1 (+https://github.com/nexus-media; media-inspector)",
        "Accept": "*/*",
    }

    async with create_ssrf_safe_async_client(
        timeout=httpx.Timeout(timeout, connect=3.5),
        headers=headers,
        allow_loopback=allow_loopback,
    ) as client:
        for _ in range(max_redirects + 1):
            try:
                async with client.stream("HEAD", current_url) as resp:
                    verify_response_peer_ip(resp, allow_loopback=allow_loopback)
                    head_status = resp.status_code
                    head_headers = httpx.Headers(resp.headers)
                    head_location = head_headers.get("location")

                if head_status in {405, 403, 400}:
                    # Some servers block HEAD; fall back to streaming GET without reading body
                    async with client.stream("GET", current_url) as stream_resp:
                        verify_response_peer_ip(stream_resp, allow_loopback=allow_loopback)
                        status = stream_resp.status_code
                        resp_headers = httpx.Headers(stream_resp.headers)
                        location = resp_headers.get("location")
                else:
                    status = head_status
                    resp_headers = head_headers
                    location = head_location
            except MediaSecurityError:
                raise
            except httpx.HTTPError as exc:
                sec_err = _extract_security_error(exc)
                if sec_err is not None:
                    raise sec_err from exc
                # Non-security network error on HEAD/GET probe (e.g., server drops HEAD):
                # try one streaming GET fallback before returning pre-validated URL without headers
                try:
                    async with client.stream("GET", current_url) as fallback_resp:
                        verify_response_peer_ip(fallback_resp, allow_loopback=allow_loopback)
                        status = fallback_resp.status_code
                        resp_headers = httpx.Headers(fallback_resp.headers)
                        location = resp_headers.get("location")
                except MediaSecurityError:
                    raise
                except httpx.HTTPError as fallback_exc:
                    sec_err2 = _extract_security_error(fallback_exc)
                    if sec_err2 is not None:
                        raise sec_err2 from fallback_exc
                    return current_url, None

            if status in {301, 302, 303, 307, 308} and location:
                next_url = urljoin(current_url, location)
                current_url = validate_and_resolve_url(next_url, allow_loopback=allow_loopback)
                continue

            resp_headers["x-nexus-http-status"] = str(status)
            return current_url, resp_headers

    raise MediaSecurityError(
        "TOO_MANY_REDIRECTS",
        "Превышено допустимое количество перенаправлений ссылки.",
        status_code=400,
    )


def sanitize_thumbnail_url(raw_url: Optional[str]) -> Optional[str]:
    """Allow only safe public http/https thumbnail URLs without credentials or local targets."""
    if not raw_url or not isinstance(raw_url, str):
        return None
    cleaned = raw_url.strip()
    if len(cleaned) > 2048 or any(ch in cleaned for ch in ("\r", "\n", "\t", "\x00")):
        return None
    parsed = urlparse(cleaned)
    if (parsed.scheme or "").lower() not in {"http", "https"}:
        return None
    if parsed.username or parsed.password:
        return None
    hostname = (parsed.hostname or "").lower().strip(".")
    if not hostname:
        return None
    try:
        _validate_hostname_policy(hostname, allow_loopback=settings.allow_loopback_for_tests)
    except MediaSecurityError:
        return None
    return cleaned


def validate_extracted_media_urls(
    info: dict,
    allow_loopback: Optional[bool] = None,
    _depth: int = 0,
) -> None:
    """
    Validate ALL stream, manifest, fragment, subtitle, and nested entry URLs extracted by
    external tools (yt-dlp) against SSRF boundaries.

    - Syntactic validation (length, control chars, scheme, credentials, blocked hostnames,
      literal IPs) ALWAYS runs on EVERY URL and is NEVER skipped by cache.
    - Only DNS resolution results are cached per (hostname, port) within a single call.
    - Security violations (SSRF_BLOCKED, UNSUPPORTED_PROTOCOL, CREDENTIALS_IN_URL, etc.)
      ALWAYS fail closed immediately.
    - Only dead alternate CDN shards inside formats/requested_formats/subtitles failing
      pure DNS_RESOLUTION_FAILED are pruned when other valid formats remain.
    """
    if _depth > 3:
        return
    if allow_loopback is None:
        allow_loopback = settings.allow_loopback_for_tests

    dns_cache: dict[tuple[str, int], Optional[MediaSecurityError]] = {}

    def _validate_url(raw: str) -> None:
        # 1. ALWAYS run full syntactic + literal-IP + blocked-hostname check (NEVER cached!)
        _parsed, _scheme, hostname, port = _validate_url_syntax(raw, allow_loopback=allow_loopback)

        # 2. Cache ONLY DNS resolution by (hostname, port)
        dns_key = (hostname, port)
        if dns_key in dns_cache:
            cached_err = dns_cache[dns_key]
            if cached_err is not None:
                raise cached_err
            return
        try:
            resolve_and_verify_host(hostname, port, allow_loopback=allow_loopback)
            dns_cache[dns_key] = None
        except MediaSecurityError as exc:
            dns_cache[dns_key] = exc
            raise

    def _collect_format_urls(fmt: dict) -> list[str]:
        urls: list[str] = []
        for field in ("url", "manifest_url", "fragment_base_url"):
            val = fmt.get(field)
            if isinstance(val, str) and val.strip():
                urls.append(val.strip())
        frag_base = fmt.get("fragment_base_url")
        fragments = fmt.get("fragments")
        if isinstance(fragments, list):
            for frag in fragments:
                if not isinstance(frag, dict):
                    continue
                f_url = frag.get("url")
                if isinstance(f_url, str) and f_url.strip():
                    urls.append(f_url.strip())
                elif isinstance(frag.get("path"), str) and frag["path"].strip():
                    f_path = frag["path"].strip()
                    if isinstance(frag_base, str) and frag_base.strip():
                        urls.append(urljoin(frag_base.strip(), f_path))
                    elif "://" in f_path:
                        urls.append(f_path)
        return urls

    # 1. Always strictly validate top-level URLs
    for key in ("url", "manifest_url", "webpage_url", "original_url"):
        val = info.get(key)
        if isinstance(val, str) and val.strip():
            _validate_url(val.strip())

    # 2. Validate formats & requested_formats (including manifest_url, fragment_base_url, fragments)
    for list_key in ("formats", "requested_formats"):
        raw_list = info.get(list_key)
        if not isinstance(raw_list, list) or not raw_list:
            continue

        valid_formats: list = []
        last_dns_error: Optional[MediaSecurityError] = None
        pruned_hosts: set[str] = set()

        for fmt in raw_list:
            if not isinstance(fmt, dict):
                valid_formats.append(fmt)
                continue
            fmt_urls = _collect_format_urls(fmt)
            if not fmt_urls:
                valid_formats.append(fmt)
                continue
            try:
                for u in fmt_urls:
                    _validate_url(u)
                valid_formats.append(fmt)
            except MediaSecurityError as exc:
                if exc.code == "DNS_RESOLUTION_FAILED":
                    last_dns_error = exc
                    bad_host = (urlparse(fmt_urls[0]).hostname or "").lower()
                    if bad_host and bad_host not in pruned_hosts:
                        pruned_hosts.add(bad_host)
                        logger.warning(
                            "Pruning unresolvable alternate CDN format host %s (DNS_RESOLUTION_FAILED)",
                            bad_host,
                        )
                    continue
                raise

        if not valid_formats and last_dns_error is not None:
            raise last_dns_error
        info[list_key] = valid_formats

    # 3. Validate subtitles & automatic_captions URLs
    for sub_key in ("subtitles", "automatic_captions"):
        sub_map = info.get(sub_key)
        if not isinstance(sub_map, dict):
            continue
        cleaned_map: dict = {}
        for lang, tracks in sub_map.items():
            if not isinstance(tracks, list):
                cleaned_map[lang] = tracks
                continue
            valid_tracks: list = []
            for track in tracks:
                if not isinstance(track, dict):
                    valid_tracks.append(track)
                    continue
                t_url = track.get("url")
                if not (isinstance(t_url, str) and t_url.strip()):
                    valid_tracks.append(track)
                    continue
                try:
                    _validate_url(t_url.strip())
                    valid_tracks.append(track)
                except MediaSecurityError as exc:
                    if exc.code == "DNS_RESOLUTION_FAILED":
                        continue
                    raise
            if valid_tracks:
                cleaned_map[lang] = valid_tracks
        info[sub_key] = cleaned_map

    # 4. Recursively validate nested playlist entries if present
    entries = info.get("entries")
    if isinstance(entries, list):
        for entry in entries:
            if isinstance(entry, dict):
                validate_extracted_media_urls(entry, allow_loopback=allow_loopback, _depth=_depth + 1)
