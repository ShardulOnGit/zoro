"""Request-level security: loopback-only Host/Origin checks, bearer-token auth, rate limits.

The brain binds to 127.0.0.1 by default, but "localhost" alone is not a security boundary:
any local process can call it, and any web page can send "simple" cross-origin POSTs to
raw-body endpoints such as ``/v1/voice``. These checks close both holes:

* ``Host`` must name a loopback address (unless remote access was explicitly enabled).
* ``Origin``, when present, must be a loopback origin (browsers always send it cross-origin).
* When an auth token is configured (the launcher always sets one), every HTTP request and
  WebSocket handshake must present ``Authorization: Bearer <token>``.

The checks run as raw ASGI middleware, before routing or body parsing, so rejected requests
cost nothing and never reach a planner, transcriber or desktop driver.
"""

from __future__ import annotations

import hmac
import ipaddress
import json
import time
from collections import deque
from typing import Any, Callable
from urllib.parse import parse_qs, urlsplit

from starlette.datastructures import Headers

LOOPBACK_NAMES = frozenset({"localhost"})

# Local HTML pages opened directly in a browser cannot send an Authorization header, so
# these GET routes also accept ``?token=<brain token>`` (the page then stores it in
# sessionStorage and uses the normal bearer header for every API call it makes).
UI_PATHS = frozenset({"/ui", "/ui/journal", "/ui/setup"})


def _strip_host_port(value: str) -> str:
    host = value.strip()
    if not host:
        return ""
    if host.startswith("["):  # [::1]:7790
        end = host.find("]")
        return host[1:end] if end != -1 else host[1:]
    # Bare IPv6 (e.g. "::1") contains several colons; only strip a single trailing :port.
    if host.count(":") == 1:
        name, _, port = host.partition(":")
        if port.isdigit():
            return name
    return host


def is_loopback_hostname(value: str) -> bool:
    host = _strip_host_port(value).rstrip(".").lower()
    if not host:
        return False
    if host in LOOPBACK_NAMES:
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def is_loopback_origin(origin: str) -> bool:
    raw = origin.strip()
    if not raw or raw.lower() == "null":
        return False
    try:
        parts = urlsplit(raw)
    except ValueError:
        return False
    if parts.scheme not in ("http", "https") or not parts.hostname:
        return False
    return is_loopback_hostname(parts.hostname)


def check_request_headers(
    headers: Headers | dict[str, str], *, allow_remote: bool = False
) -> tuple[int, str, str] | None:
    """Return ``(status, error, message)`` when Host/Origin are unacceptable."""
    host = headers.get("host")
    if not host:
        return (400, "invalid_host", "The Host header is missing.")
    if not allow_remote and not is_loopback_hostname(host):
        return (
            403,
            "forbidden_host",
            "Zoro only accepts requests addressed to a loopback host (127.0.0.1 / localhost).",
        )
    origin = headers.get("origin")
    if origin is not None and not allow_remote and not is_loopback_origin(origin):
        return (
            403,
            "forbidden_origin",
            "Cross-origin requests are not accepted. Use the Zoro app or a loopback client.",
        )
    return None


def bearer_token(headers: Headers | dict[str, str]) -> str | None:
    raw = headers.get("authorization")
    if not raw:
        return None
    scheme, _, value = raw.partition(" ")
    if scheme.lower() != "bearer":
        return None
    token = value.strip()
    return token or None


def token_matches(provided: str | None, expected: str | None) -> bool:
    """Constant-time comparison; no expected token means auth is disabled (dev mode)."""
    if not expected:
        return True
    if not provided:
        return False
    return hmac.compare_digest(provided.encode("utf-8"), expected.encode("utf-8"))


class RateLimiter:
    """Sliding-window limiter: at most ``limit`` events per ``window_seconds``."""

    def __init__(self, limit: int, window_seconds: float = 60.0) -> None:
        self.limit = max(1, int(limit))
        self.window_seconds = float(window_seconds)
        self._events: deque[float] = deque()

    def check(self, now: float | None = None) -> tuple[bool, float]:
        now = time.monotonic() if now is None else now
        cutoff = now - self.window_seconds
        while self._events and self._events[0] <= cutoff:
            self._events.popleft()
        if len(self._events) >= self.limit:
            return False, max(0.0, self._events[0] + self.window_seconds - now)
        self._events.append(now)
        return True, 0.0


def _json_response(
    status: int, error: str, message: str, extra_headers: dict[str, str] | None = None
) -> tuple[bytes, list[tuple[bytes, bytes]], bytes]:
    body = json.dumps({"ok": False, "error": error, "message": message}).encode("utf-8")
    headers: list[tuple[bytes, bytes]] = [
        (b"content-type", b"application/json"),
        (b"content-length", str(len(body)).encode("ascii")),
        (b"cache-control", b"no-store"),
    ]
    for name, value in (extra_headers or {}).items():
        headers.append((name.encode("latin-1"), value.encode("latin-1")))
    return b"", headers, body


class SecurityMiddleware:
    """Raw ASGI middleware enforcing Host/Origin and bearer-token auth on HTTP and WS."""

    def __init__(self, app: Callable[..., Any], settings: Any) -> None:
        self.app = app
        self.settings = settings

    async def __call__(self, scope: dict[str, Any], receive: Any, send: Any) -> None:
        kind = scope.get("type")
        if kind not in ("http", "websocket"):
            await self.app(scope, receive, send)
            return

        headers = Headers(scope=scope)
        problem = check_request_headers(
            headers, allow_remote=bool(self.settings.allow_remote)
        )
        if problem is not None:
            status, error, message = problem
            if kind == "websocket":
                await send({"type": "websocket.close", "code": 4403, "reason": error})
                return
            _, response_headers, body = _json_response(status, error, message)
            await send(
                {
                    "type": "http.response.start",
                    "status": status,
                    "headers": response_headers,
                }
            )
            await send({"type": "http.response.body", "body": body})
            return

        expected = self.settings.auth_token
        provided = bearer_token(headers)
        if (
            not provided
            and expected
            and kind == "http"
            and scope.get("method", "GET").upper() in ("GET", "HEAD")
            and str(scope.get("path") or "").rstrip("/") in UI_PATHS
        ):
            query = parse_qs(scope.get("query_string", b"").decode("latin-1"))
            values = query.get("token") or []
            provided = values[0] if values else None
        if expected and not token_matches(provided, expected):
            if kind == "websocket":
                await send(
                    {"type": "websocket.close", "code": 4401, "reason": "unauthorized"}
                )
                return
            _, response_headers, body = _json_response(
                401,
                "unauthorized",
                "A valid Authorization: Bearer token is required.",
                extra_headers={"www-authenticate": "Bearer"},
            )
            await send(
                {
                    "type": "http.response.start",
                    "status": 401,
                    "headers": response_headers,
                }
            )
            await send({"type": "http.response.body", "body": body})
            return

        await self.app(scope, receive, send)


__all__ = [
    "RateLimiter",
    "SecurityMiddleware",
    "bearer_token",
    "check_request_headers",
    "is_loopback_hostname",
    "is_loopback_origin",
    "token_matches",
    "UI_PATHS",
]
