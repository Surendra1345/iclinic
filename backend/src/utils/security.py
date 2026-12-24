"""Client address detection and a small in-memory rate limiter for the public endpoints.

The limiter keeps its counts in this process only. That is enough to stop one visitor from hammering a paid
endpoint (chat, speech, outbound calls), but with several backend processes each keeps its own count.
"""
import ipaddress
import time
from collections import deque
from typing import Callable, Deque, Dict, Optional, Tuple

from fastapi import HTTPException, Request

from src.config.settings import settings


def _parse_ip(value: str) -> Optional[ipaddress._BaseAddress]:
    try:
        return ipaddress.ip_address(value.strip())
    except ValueError:
        return None


# Addresses that belong to our own network (Docker, a load balancer, a developer's laptop), never to a visitor.
_INTERNAL_NETWORKS = tuple(ipaddress.ip_network(n) for n in (
    "10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "127.0.0.0/8", "169.254.0.0/16", "100.64.0.0/10",
    "::1/128", "fc00::/7", "fe80::/10",
))


def _is_internal(address: ipaddress._BaseAddress) -> bool:
    mapped = getattr(address, "ipv4_mapped", None)
    address = mapped or address
    return any(address.version == net.version and address in net for net in _INTERNAL_NETWORKS)


def client_ip(request: Request) -> str:
    """The visitor's address, also when a proxy (Caddy, nginx) sits in front of the backend.

    X-Forwarded-For is only believed when the direct peer is an internal address, which means our own proxy.
    A request that reaches the backend directly cannot choose its own address this way. Entries are read from
    the right: the right-most public address is the one our proxy saw, anything to its left can be forged.
    """
    peer = request.client.host if request.client else "unknown"
    peer_ip = _parse_ip(peer)
    forwarded = request.headers.get("x-forwarded-for", "")
    if not forwarded or peer_ip is None or not _is_internal(peer_ip):
        return peer
    entries = [part.strip() for part in forwarded.split(",") if part.strip()]
    parsed = [(entry, _parse_ip(entry)) for entry in entries]
    for entry, address in reversed(parsed):
        if address is not None and not _is_internal(address):
            return str(address)
    for entry, address in parsed:  # only internal addresses (local development): the first one is the client
        if address is not None:
            return str(address)
    return peer


class SlidingWindowLimiter:
    """Allows `limit` hits per `window_seconds` for each key."""

    def __init__(self, limit: int, window_seconds: float, clock: Callable[[], float] = time.monotonic) -> None:
        self.limit = limit
        self.window = window_seconds
        self._clock = clock
        self._hits: Dict[str, Deque[float]] = {}

    def hit(self, key: str) -> Tuple[bool, int]:
        """Record one request. Returns (allowed, seconds until a request would be allowed again)."""
        now = self._clock()
        cutoff = now - self.window
        hits = self._hits.setdefault(key, deque())
        while hits and hits[0] <= cutoff:
            hits.popleft()
        if len(hits) >= self.limit:
            return False, max(1, int(hits[0] + self.window - now) + 1)
        hits.append(now)
        if len(self._hits) > 10_000:
            self._forget_idle(cutoff)
        return True, 0

    def _forget_idle(self, cutoff: float) -> None:
        for key in [k for k, hits in self._hits.items() if not hits or hits[-1] <= cutoff]:
            del self._hits[key]


def rate_limited(name: str, limit: int, window_seconds: float):
    """A FastAPI dependency: `dependencies=[Depends(rate_limited("chat", 30, 60))]` on a route."""
    limiter = SlidingWindowLimiter(limit, window_seconds)

    async def dependency(request: Request) -> None:
        if not settings.RATE_LIMIT_ENABLED:
            return
        allowed, retry_after = limiter.hit(f"{name}:{client_ip(request)}")
        if not allowed:
            raise HTTPException(
                status_code=429,
                detail="Too many requests. Please slow down and try again shortly.",
                headers={"Retry-After": str(retry_after)},
            )

    return dependency
