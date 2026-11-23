"""
<copyright company="Aspose" file="core/utils/cloud.py">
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

One wrapper around every Aspose Cloud SDK call: retry transient failures.

The SDK surfaces HTTP failures as :class:`asposecellscloud.rest.ApiException`
(``status``/``headers``) and lets urllib3 connection/timeout errors propagate.
A retry is only safe when the backend rejected the request before applying it.
Idempotent calls therefore retry **429/502/503/504** responses and connection
errors by default, while deliberately not retrying 500s or arbitrary
exceptions. Callers doing a non-idempotent mutation pass
``retry_connection=False``: that narrows retries to **429** only, because a
502/503/504 can be emitted after the mutation succeeded and replaying it would
duplicate the edit. ``attempts=1`` disables retries entirely.
"""

from __future__ import annotations

import logging
import os
import random
import time

logger = logging.getLogger("mcp.cloud")

RETRYABLE_STATUS = frozenset({429, 502, 503, 504})
# A non-idempotent call may only be replayed when the backend definitely did not
# process it. 429 means "rejected before execution"; 502/503/504 may be emitted
# by a gateway *after* the mutation succeeded, so replaying those can duplicate
# an edit.
SAFE_REPLAY_STATUS = frozenset({429})
DEFAULT_ATTEMPTS = 3
DEFAULT_BASE_DELAY = 0.5
DEFAULT_MAX_DELAY = 8.0
# Cap an upstream Retry-After: an untrusted/proxied error page can otherwise pin
# a worker thread for hours with a single header.
MAX_RETRY_AFTER = 60.0

_CONNECTION_TYPES = frozenset({
    "ConnectionError",
    "ConnectTimeoutError",
    "MaxRetryError",
    "NewConnectionError",
    "ProtocolError",
    "ReadTimeoutError",
    "TimeoutError",
    "ConnectionResetError",
    "RemoteDisconnected",
    "NameResolutionError",
})


def _int_env(name: str, default: int) -> int:
    raw = os.getenv(name)
    if raw is None or not str(raw).strip():
        return default
    try:
        return int(float(raw))
    except ValueError:
        return default


def _float_env(name: str, default: float) -> float:
    raw = os.getenv(name)
    if raw is None or not str(raw).strip():
        return default
    try:
        return float(raw)
    except ValueError:
        return default


def _status_of(exc: BaseException) -> int | None:
    status = getattr(exc, "status", None)
    try:
        return int(status) if status is not None else None
    except (TypeError, ValueError):
        return None


def _is_connection_error(exc: BaseException) -> bool:
    if isinstance(exc, (ConnectionError, TimeoutError)):
        return True
    module = type(exc).__module__ or ""
    return type(exc).__name__ in _CONNECTION_TYPES or module.startswith("urllib3")


def _retry_after(exc: BaseException) -> float | None:
    headers = getattr(exc, "headers", None)
    if not headers:
        return None
    try:
        items = headers.items() if hasattr(headers, "items") else headers
        for key, value in items:
            if str(key).lower() == "retry-after":
                return min(MAX_RETRY_AFTER, max(0.0, float(value)))
    except (TypeError, ValueError, AttributeError):
        return None
    return None


def _should_retry(exc: BaseException, retry_connection: bool = True) -> bool:
    status = _status_of(exc)
    if status is not None:
        if not retry_connection:
            # Non-idempotent call: only replay when the backend rejected the
            # request outright. A 502/503/504 can arrive after the mutation was
            # applied, so retrying it may duplicate the edit.
            return status in SAFE_REPLAY_STATUS
        return status in RETRYABLE_STATUS
    return retry_connection and _is_connection_error(exc)


def call_cloud(fn, *args, attempts: int | None = None,
               retry_connection: bool = True, **kwargs):
    """Call ``fn(*args, **kwargs)`` with bounded exponential backoff.

    ``attempts`` <= 1 disables retries. ``retry_connection=False`` is for
    non-idempotent edits: it retries only 429 (definitely not processed) and
    never connection errors or 502/503/504 (a lost response cannot prove the
    mutation did not happen). ``Retry-After`` is capped at
    :data:`MAX_RETRY_AFTER` seconds. Environment overrides:
    ``MCP_CLOUD_RETRY_ATTEMPTS`` and ``MCP_CLOUD_RETRY_BASE_DELAY_SECONDS``.
    """
    if attempts is None:
        attempts = _int_env("MCP_CLOUD_RETRY_ATTEMPTS", DEFAULT_ATTEMPTS)
    attempts = max(1, attempts)
    base = max(0.0, _float_env("MCP_CLOUD_RETRY_BASE_DELAY_SECONDS", DEFAULT_BASE_DELAY))

    for attempt in range(1, attempts + 1):
        try:
            return fn(*args, **kwargs)
        except BaseException as exc:  # noqa: BLE001 - re-raised below when not retryable
            if attempt >= attempts or not _should_retry(exc, retry_connection):
                raise
            delay = _retry_after(exc)
            if delay is None:
                delay = min(DEFAULT_MAX_DELAY, base * (2 ** (attempt - 1)))
                delay += random.uniform(0, min(0.25, base))
            logger.warning(
                "Cloud call %s failed (attempt %d/%d, status=%s); retrying in %.2fs",
                getattr(fn, "__name__", "cloud-call"), attempt, attempts,
                _status_of(exc), delay)
            time.sleep(delay)
    raise AssertionError("unreachable")  # pragma: no cover
