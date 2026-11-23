"""
<copyright company="Aspose" file="core/auth.py">
  Copyright (c) 2026 Aspose.Cells Cloud
</copyright>
<summary>
 Permission is hereby granted, free of charge, to any person obtaining a copy
 of this software and associated documentation files (the "Software"), to deal
 in the Software without restriction, including without limitation the rights
 to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
 copies of the Software, and to permit persons to whom the Software is
 furnished to do so, subject to the following conditions:

 The above copyright notice and this permission notice shall be included in all
 copies or substantial portions of the Software.

 THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
 IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
 FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
 AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
 LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
 OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
 SOFTWARE.
</summary>

Optional API-key authentication and request throttling for HTTP transports.

The server is deliberately anonymous by default (``MCP_AUTH_MODE=off``) so a
local ``stdio`` connection and the shipped same-origin browser client keep
working with no setup.  Any deployment that exposes the streamable-http/SSE
endpoints to the internet should switch to ``MCP_AUTH_MODE=apikey``: every
request except the liveness/readiness probes and the client page then has to
carry a key, and the caller is subject to the optional per-minute and daily
quota limits.

Keys are never stored in plaintext: ``MCP_API_KEY_HASHES`` is a comma-separated
list of **SHA-256 hex digests**.  Produce one with::

    python -c "import hashlib,sys; print(hashlib.sha256(sys.argv[1].encode()).hexdigest())" 'my-key'

Clients send the raw key in ``Authorization: Bearer <key>`` or ``X-API-Key``.

The limiter and quota counters are in-process.  With the default single replica
that is exact; if the deployment is ever scaled out, put the same limits in the
Ingress (nginx ``limit_req``) or back the counters with a shared store.
"""

from __future__ import annotations

import contextvars
import hashlib
import hmac
import json
import logging
import math
import os
import threading
import time
import uuid as _uuid
from dataclasses import dataclass

from starlette.datastructures import MutableHeaders

AUTH_MODE_ENV = "MCP_AUTH_MODE"
API_KEY_HASHES_ENV = "MCP_API_KEY_HASHES"
RATE_LIMIT_ENV = "MCP_RATE_LIMIT_PER_MINUTE"
DAILY_CALLS_ENV = "MCP_DAILY_CALL_LIMIT"
DAILY_BYTES_ENV = "MCP_DAILY_BYTES_LIMIT"

# Endpoints a probe or a browser needs before it can present a key.  The
# download route below the /files/ prefix carries its own short-lived HMAC
# token, so it is also reachable without an API key (the token is the
# credential); its handler validates the signature before touching storage.
_PUBLIC_PATHS = frozenset({
    "/cells/mcp/health",
    "/cells/mcp/ready",
    "/cells/mcp/version",
    "/cells/mcp/client",
})
_PUBLIC_PREFIXES = ("/cells/mcp/files/",)

logger = logging.getLogger("mcp.auth")

# The identity (key hash or client IP) for the request currently being served.
# FastMCP executes tool calls inside the request task, so the tool middleware
# can attribute bytes to the same caller that the HTTP middleware admitted.
_IDENTITY: contextvars.ContextVar[str | None] = contextvars.ContextVar(
    "mcp_identity", default=None
)

_LOCK = threading.Lock()
# ident -> (tokens, last_refill_monotonic)
_BUCKETS: dict[str, tuple[float, float]] = {}
# ident -> (utc_day_number, calls_used, bytes_used)
_DAILY: dict[str, tuple[int, int, int]] = {}

# Safety valve for unique callers (spoofed/rotating addresses, key rotation).
# Well above any realistic concurrent caller count, so pruning is rare; it only
# exists to keep a public server's process memory bounded.
_MAX_LIMIT_ENTRIES = 10_000


def _prune_limit_state(now: float) -> None:
    """Drop stale limiter entries; called with ``_LOCK`` held.

    A bucket that has refilled to its full burst behaves exactly like a fresh
    identity, so it can be removed. Daily entries from a previous UTC day are
    stale for the same reason. The hard cap is a last resort between GC passes:
    it may reset the oldest bucket, which can only let one caller through a
    little early — never exceed the configured rate by more than one request.
    """
    # Prune at >= (not >) so the entry about to be inserted still leaves the
    # mapping at the cap instead of cap+1.
    if len(_BUCKETS) >= _MAX_LIMIT_ENTRIES:
        limit = rate_limit_per_minute()
        if limit <= 0:
            _BUCKETS.clear()
        else:
            rate = limit / 60.0
            burst = float(max(1, limit))
            for ident, (tokens, last) in list(_BUCKETS.items()):
                if tokens + (now - last) * rate >= burst:
                    del _BUCKETS[ident]
            while len(_BUCKETS) >= _MAX_LIMIT_ENTRIES and _BUCKETS:
                _BUCKETS.pop(next(iter(_BUCKETS)))
    if len(_DAILY) >= _MAX_LIMIT_ENTRIES:
        day = _today()
        for ident, (used_day, _calls, _bytes) in list(_DAILY.items()):
            if used_day != day:
                del _DAILY[ident]
        while len(_DAILY) >= _MAX_LIMIT_ENTRIES and _DAILY:
            _DAILY.pop(next(iter(_DAILY)))


@dataclass(frozen=True)
class LimitDecision:
    allowed: bool
    retry_after: int = 0


def auth_mode() -> str:
    """Return ``"apikey"`` or ``"off"``.

    Unknown non-empty values are treated as ``apikey`` (fail closed): a typo in
    ``MCP_AUTH_MODE`` must never silently expose an anonymous, billable service.
    Readiness then fails until a valid key hash is configured, which surfaces
    the mistake to the operator instead of leaving the endpoint open.
    """
    raw = (os.getenv(AUTH_MODE_ENV) or "off").strip().lower()
    if raw in {"off", "none", "anonymous", ""}:
        return "off"
    if raw not in {"apikey", "api-key", "key", "on", "required"}:
        logger.warning("Unknown %s=%r; treating authentication as required.",
                       AUTH_MODE_ENV, raw)
    return "apikey"


def configured_key_hashes() -> tuple[str, ...]:
    """Valid SHA-256 hex digests from ``MCP_API_KEY_HASHES`` (invalid entries ignored)."""
    raw = os.getenv(API_KEY_HASHES_ENV) or ""
    hashes = []
    for part in raw.split(","):
        candidate = part.strip().lower()
        if len(candidate) == 64 and all(c in "0123456789abcdef" for c in candidate):
            hashes.append(candidate)
        elif candidate:
            logger.warning("Ignoring malformed %s entry (expected a SHA-256 hex digest).",
                           API_KEY_HASHES_ENV)
    return tuple(hashes)


def key_id(raw_key: str) -> str:
    """Stable, non-reversible identifier for a presented key (safe to log)."""
    return hashlib.sha256(raw_key.encode("utf-8")).hexdigest()


def _presented_key(scope) -> str | None:
    headers = {k.lower(): v for k, v in scope.get("headers") or []}
    auth = headers.get(b"authorization", b"").decode("latin-1").strip()
    if auth.lower().startswith("bearer "):
        return auth[7:].strip() or None
    api_key = headers.get(b"x-api-key", b"").decode("latin-1").strip()
    return api_key or None


def identify(scope) -> str | None:
    """Return the caller's key id when a configured key is presented, else ``None``.

    An unknown key is treated as no key so ``apikey`` mode rejects it instead of
    silently admitting it as an anonymous caller.
    """
    raw = _presented_key(scope)
    if not raw:
        return None
    digest = key_id(raw)
    for expected in configured_key_hashes():
        if hmac.compare_digest(digest, expected):
            return digest
    return None


def client_identity(scope) -> str:
    """Key id when authenticated, else a stable per-address label."""
    return identify(scope) or f"ip:{_client_host(scope)}"


def _client_host(scope) -> str:
    client = scope.get("client")
    return client[0] if client else "unknown"


def current_identity() -> str | None:
    return _IDENTITY.get()


def set_identity(identity: str):
    return _IDENTITY.set(identity)


def reset_identity(token) -> None:
    _IDENTITY.reset(token)


def _int_env(name: str) -> int:
    raw = os.getenv(name)
    if raw is None or not str(raw).strip():
        return 0
    try:
        value = int(float(raw))
    except ValueError:
        return 0
    return value if value > 0 else 0


def rate_limit_per_minute() -> int:
    return _int_env(RATE_LIMIT_ENV)


def daily_call_limit() -> int:
    return _int_env(DAILY_CALLS_ENV)


def daily_bytes_limit() -> int:
    return _int_env(DAILY_BYTES_ENV)


def _today() -> int:
    return int(time.time() // 86400)


def check_rate_limit(identity: str, now: float | None = None) -> LimitDecision:
    """Token-bucket admission for ``identity`` (disabled when the limit is 0)."""
    limit = rate_limit_per_minute()
    if limit <= 0:
        return LimitDecision(True)
    now = time.monotonic() if now is None else now
    rate = limit / 60.0
    burst = float(max(1, limit))
    with _LOCK:
        _prune_limit_state(now)
        tokens, last = _BUCKETS.get(identity, (burst, now))
        tokens = min(burst, tokens + (now - last) * rate)
        if tokens >= 1.0:
            _BUCKETS[identity] = (tokens - 1.0, now)
            return LimitDecision(True)
        _BUCKETS[identity] = (tokens, now)
        retry_after = max(1, math.ceil((1.0 - tokens) / rate))
        return LimitDecision(False, retry_after)


def check_daily_quota(identity: str) -> LimitDecision:
    """Reject when the caller has used this UTC day's call or byte allowance."""
    call_limit = daily_call_limit()
    byte_limit = daily_bytes_limit()
    if call_limit <= 0 and byte_limit <= 0:
        return LimitDecision(True)
    day = _today()
    with _LOCK:
        _prune_limit_state(time.monotonic())
        used_day, calls, nbytes = _DAILY.get(identity, (day, 0, 0))
        if used_day != day:
            used_day, calls, nbytes = day, 0, 0
        if call_limit and calls >= call_limit:
            return LimitDecision(False, _seconds_until_utc_midnight())
        if byte_limit and nbytes >= byte_limit:
            return LimitDecision(False, _seconds_until_utc_midnight())
        _DAILY[identity] = (used_day, calls + 1, nbytes)
        return LimitDecision(True)


def record_bytes(identity: str | None, nbytes: int) -> None:
    """Attribute ``nbytes`` to the caller for the daily byte quota."""
    if not identity or nbytes <= 0 or daily_bytes_limit() <= 0:
        return
    day = _today()
    with _LOCK:
        _prune_limit_state(time.monotonic())
        used_day, calls, used = _DAILY.get(identity, (day, 0, 0))
        if used_day != day:
            used_day, calls, used = day, 0, 0
        _DAILY[identity] = (used_day, calls, used + int(nbytes))


def consume_bytes(identity: str | None, nbytes: int) -> LimitDecision:
    """Account for bytes and reject when the daily allowance would be exceeded.

    This is the admission check for the raw upload/download routes, which never
    pass through :class:`core.observability.ToolMetricsMiddleware` (the place
    that usually calls :func:`record_bytes`). Bytes are counted only when the
    transfer is admitted, and a transfer that exactly reaches the limit is
    allowed.
    """
    limit = daily_bytes_limit()
    if not identity or nbytes <= 0 or limit <= 0:
        return LimitDecision(True)
    day = _today()
    with _LOCK:
        _prune_limit_state(time.monotonic())
        used_day, calls, used = _DAILY.get(identity, (day, 0, 0))
        if used_day != day:
            used_day, calls, used = day, 0, 0
        if used + int(nbytes) > limit:
            return LimitDecision(False, _seconds_until_utc_midnight())
        _DAILY[identity] = (used_day, calls, used + int(nbytes))
        return LimitDecision(True)


def _seconds_until_utc_midnight() -> int:
    now = time.time()
    return max(1, int(86400 - (now % 86400)))


def reset_limits() -> None:
    """Clear all limiter/quota state (tests, or after a configuration change)."""
    with _LOCK:
        _BUCKETS.clear()
        _DAILY.clear()


def _is_public(path: str) -> bool:
    return path in _PUBLIC_PATHS or path.startswith(_PUBLIC_PREFIXES)


async def _send_json(send, status: int, payload: dict, extra_headers: dict[str, str] | None = None,
                     request_id: str | None = None) -> None:
    body = json.dumps(payload).encode("utf-8")
    headers = {
        "content-type": "application/json",
        "content-length": str(len(body)),
    }
    if request_id:
        headers["x-request-id"] = request_id
    if extra_headers:
        headers.update({k.lower(): v for k, v in extra_headers.items()})
    await send({
        "type": "http.response.start",
        "status": status,
        "headers": [(k.encode("latin-1"), v.encode("latin-1")) for k, v in headers.items()],
    })
    await send({"type": "http.response.body", "body": body})


class AuthAndLimitMiddleware:
    """ASGI middleware enforcing API keys, request rate and daily quotas.

    Installed through ``FastMCP.run(..., middleware=[Middleware(AuthAndLimitMiddleware)])``
    so it covers the MCP transport and every custom route (health probes and
    the client page excepted).  A request id is generated or propagated on every
    response, including the exempt routes.
    """

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        path = scope.get("path", "")
        method = scope.get("method", "GET")
        headers = {k.lower(): v for k, v in scope.get("headers") or []}
        request_id = headers.get(b"x-request-id", b"").decode("latin-1").strip() or _uuid.uuid4().hex
        scope.setdefault("state", {})["request_id"] = request_id
        started = time.perf_counter()
        status = [500]

        async def send_with_id(message):
            if message["type"] == "http.response.start":
                status[0] = int(message.get("status", 500))
                MutableHeaders(scope=message)["x-request-id"] = request_id
            await send(message)

        def record(status_code: int) -> None:
            try:
                from core import observability
                observability.record_http_request(method, path, status_code,
                                                  time.perf_counter() - started)
            except Exception:
                pass

        try:
            if auth_mode() == "apikey" and not _is_public(path) and identify(scope) is None:
                try:
                    from core import observability
                    observability.record_rejection("unauthorized")
                except Exception:
                    pass
                await _send_json(
                    send, 401,
                    {"error": "unauthorized", "detail": "Provide a valid API key."},
                    {"www-authenticate": "Bearer"}, request_id)
                record(401)
                return

            identity = client_identity(scope)
            decision = check_rate_limit(identity)
            if not decision.allowed:
                try:
                    from core import observability
                    observability.record_rejection("rate_limited")
                except Exception:
                    pass
                await _send_json(
                    send, 429,
                    {"error": "rate_limited", "detail": "Too many requests; retry later."},
                    {"retry-after": str(decision.retry_after)}, request_id)
                record(429)
                return
            # Probes/client page/signed downloads are not billable tool calls;
            # they are rate-limited above but do not consume the daily quota.
            decision = check_daily_quota(identity) if not _is_public(path) else LimitDecision(True)
            if not decision.allowed:
                try:
                    from core import observability
                    observability.record_rejection("quota_exceeded")
                except Exception:
                    pass
                await _send_json(
                    send, 429,
                    {"error": "quota_exceeded",
                     "detail": "Daily call or byte quota exhausted; retry after midnight UTC."},
                    {"retry-after": str(decision.retry_after)}, request_id)
                record(429)
                return

            token = set_identity(identity)
            try:
                await self.app(scope, receive, send_with_id)
            finally:
                reset_identity(token)
            record(status[0])
        except BaseException:
            record(500)
            raise


def readiness_problem() -> dict | None:
    """Configuration error that should make ``/ready`` fail, if any."""
    if auth_mode() == "apikey" and not configured_key_hashes():
        return {
            "error": "authentication is enabled but no valid key hash is configured",
            "hint": f"set {API_KEY_HASHES_ENV} to one or more SHA-256 hex digests",
        }
    return None
