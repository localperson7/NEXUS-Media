import ipaddress
import time
from collections import OrderedDict, deque
from typing import Deque

from fastapi import HTTPException, Request

from app.config import settings


_TRUSTED_PROXY_NETWORKS = (
    ipaddress.ip_network("127.0.0.0/8"),
    ipaddress.ip_network("10.0.0.0/8"),
    ipaddress.ip_network("172.16.0.0/12"),
    ipaddress.ip_network("192.168.0.0/16"),
    ipaddress.ip_network("100.64.0.0/10"),
    ipaddress.ip_network("169.254.0.0/16"),
    ipaddress.ip_network("::1/128"),
    ipaddress.ip_network("fc00::/7"),
    ipaddress.ip_network("fe80::/10"),
)


def _is_trusted_proxy_peer(peer_ip: str) -> bool:
    """
    Only accept X-Forwarded-For when the direct TCP peer itself is a local/private reverse proxy
    (loopback, RFC1918, CGNAT 100.64.0.0/10, ULA/link-local). Direct public peers can never spoof XFF.
    """
    if peer_ip in {"local", "testclient"}:
        return True
    try:
        ip_obj = ipaddress.ip_address(peer_ip)
    except ValueError:
        return False
    if isinstance(ip_obj, ipaddress.IPv6Address) and ip_obj.ipv4_mapped:
        ip_obj = ip_obj.ipv4_mapped
    return any(ip_obj in net for net in _TRUSTED_PROXY_NETWORKS if ip_obj.version == net.version)


def resolve_client_ip(request: Request) -> str:
    """
    Identify client IP safely without trusting arbitrary client-supplied X-Forwarded-For values.

    - When trust_proxy_headers is False (default): always use direct socket peer IP.
    - When trust_proxy_headers is True (single trusted reverse proxy):
      verify the direct socket peer is a private/loopback proxy first, then parse ONLY the
      rightmost valid IP in X-Forwarded-For (never the client-spoofable leftmost value).
      Direct public peers or malformed headers fall back safely to the direct socket peer IP.
    """
    peer_ip = request.client.host if (request.client and request.client.host) else "local"
    if not settings.trust_proxy_headers:
        return peer_ip

    if not _is_trusted_proxy_peer(peer_ip):
        return peer_ip

    raw_xff = request.headers.get("x-forwarded-for")
    if not raw_xff:
        return peer_ip

    # Walk from rightmost entry (appended by the trusted edge proxy)
    for part in reversed(raw_xff.split(",")):
        candidate = part.strip()
        if not candidate or len(candidate) > 64:
            continue
        try:
            normalized = str(ipaddress.ip_address(candidate))
            return normalized
        except ValueError:
            continue

    return peer_ip


class SlidingWindowRateLimiter:
    """Bounded-memory sliding-window rate limiter with LRU eviction."""

    def __init__(
        self,
        max_requests: int,
        window_seconds: int = 60,
        max_keys: int = 2048,
    ) -> None:
        self.max_requests = max(1, max_requests)
        self.window_seconds = window_seconds
        self.max_keys = max(16, max_keys)
        self._hits: OrderedDict[str, Deque[float]] = OrderedDict()

    def _prune_key(self, client_key: str, cutoff: float) -> Deque[float] | None:
        bucket = self._hits.get(client_key)
        if bucket is None:
            return None
        while bucket and bucket[0] < cutoff:
            bucket.popleft()
        if not bucket:
            del self._hits[client_key]
            return None
        return bucket

    def _evict_if_full(self, cutoff: float) -> None:
        if len(self._hits) < self.max_keys:
            return
        # First sweep stale keys from oldest side
        for key in list(self._hits.keys()):
            self._prune_key(key, cutoff)
            if len(self._hits) < self.max_keys:
                return
        # Hard memory cap: evict least-recently-used keys
        while len(self._hits) >= self.max_keys:
            self._hits.popitem(last=False)

    def is_exceeded(self, client_key: str) -> bool:
        """Non-recording check: True if client_key has already reached max_requests in the current window."""
        now = time.monotonic()
        cutoff = now - self.window_seconds
        bucket = self._prune_key(client_key, cutoff)
        return bucket is not None and len(bucket) >= self.max_requests

    def check(self, client_key: str) -> None:
        now = time.monotonic()
        cutoff = now - self.window_seconds
        bucket = self._prune_key(client_key, cutoff)

        if bucket is not None:
            if len(bucket) >= self.max_requests:
                self._hits.move_to_end(client_key)
                raise HTTPException(
                    status_code=429,
                    detail={
                        "code": "RATE_LIMITED",
                        "message": "Слишком много запросов. Пожалуйста, подождите минуту перед следующей попыткой.",
                    },
                )
            bucket.append(now)
            self._hits.move_to_end(client_key)
            return

        self._evict_if_full(cutoff)
        new_bucket: Deque[float] = deque([now])
        self._hits[client_key] = new_bucket

    def record_hit(self, client_key: str) -> None:
        """Record a hit and raise 429 if the limit is exceeded."""
        self.check(client_key)

    def key_count(self) -> int:
        return len(self._hits)

    def reset(self) -> None:
        self._hits.clear()


rate_limiter = SlidingWindowRateLimiter(
    max_requests=settings.rate_limit_per_minute,
    window_seconds=60,
    max_keys=settings.rate_limit_max_keys,
)

auth_per_ip_limiter = SlidingWindowRateLimiter(
    max_requests=settings.auth_rate_limit_per_minute,
    window_seconds=60,
    max_keys=settings.rate_limit_max_keys,
)

auth_global_limiter = SlidingWindowRateLimiter(
    max_requests=settings.auth_global_rate_limit_per_minute,
    window_seconds=60,
    max_keys=16,
)

unauth_per_ip_limiter = SlidingWindowRateLimiter(
    max_requests=settings.unauth_rate_limit_per_minute,
    window_seconds=60,
    max_keys=settings.rate_limit_max_keys,
)

unauth_global_limiter = SlidingWindowRateLimiter(
    max_requests=settings.unauth_global_rate_limit_per_minute,
    window_seconds=60,
    max_keys=16,
)


def reset_all_rate_limiters() -> None:
    rate_limiter.reset()
    auth_per_ip_limiter.reset()
    auth_global_limiter.reset()
    unauth_per_ip_limiter.reset()
    unauth_global_limiter.reset()


async def enforce_rate_limit(request: Request) -> None:
    client_ip = resolve_client_ip(request)
    rate_limiter.check(client_ip)


async def enforce_auth_rate_limit(request: Request) -> None:
    """
    Two-tier authentication rate limiter for login endpoint:
    1. Independent global cap across ALL sources (prevents IP rotation / header spoofing bypass).
    2. Per-client bounded-memory cap.
    """
    auth_global_limiter.check("__global_auth__")
    client_ip = resolve_client_ip(request)
    auth_per_ip_limiter.check(client_ip)


def enforce_auth_lockout_before_verify(request: Request) -> None:
    """
    Oracle-free pre-verification gate: if either the global or per-IP auth failure bucket is
    already saturated, reject credential verification immediately with HTTP 429 BEFORE comparing
    any secret so attackers cannot distinguish valid vs invalid tokens once rate-limited.
    """
    client_ip = resolve_client_ip(request)
    if auth_global_limiter.is_exceeded("__global_auth__") or auth_per_ip_limiter.is_exceeded(client_ip):
        raise HTTPException(
            status_code=429,
            detail={
                "code": "RATE_LIMITED",
                "message": "Слишком много неудачных попыток аутентификации. Повторите попытку через минуту.",
            },
        )


def record_failed_auth_attempt(request: Request) -> None:
    """
    Charge both the global and per-IP auth failure limiters when an invalid X-Nexus-Token or
    session cookie is presented on ANY endpoint (including /api/auth/status, /api/health, and
    protected API routes).
    """
    auth_global_limiter.check("__global_auth__")
    client_ip = resolve_client_ip(request)
    auth_per_ip_limiter.check(client_ip)


def enforce_unauthenticated_rate_limit(request: Request) -> None:
    """
    Bound CPU / event-loop consumption from unauthenticated requests without credentials
    (401 floods, /api/auth/status floods, /api/auth/logout floods, /api/health floods).
    """
    unauth_global_limiter.check("__global_unauth__")
    client_ip = resolve_client_ip(request)
    unauth_per_ip_limiter.check(client_ip)
