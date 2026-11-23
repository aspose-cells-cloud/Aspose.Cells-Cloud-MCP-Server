"""
<copyright company="Aspose" file="core/utils/spreadsheet_util.py">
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
"""

import base64
import binascii
import os
import re
import socket
import threading
from urllib.parse import urlparse

from asposecellscloud import ApiClient, CellsApi

# Bounds every HTTP call the Aspose SDK makes. The SDK configures no timeout on
# its urllib3 pool, so without this a stalled backend (or a blackholed route)
# hangs the MCP tool call forever. urllib3 leaves the socket default untouched
# when no explicit timeout is given, so setting it here caps connect+read on all
# SDK requests — including the OAuth token refresh that CellsApi performs in its
# constructor.
_CLOUD_TIMEOUT_ENV = "MCP_CLOUD_TIMEOUT_SECONDS"
_DEFAULT_CLOUD_TIMEOUT = 300.0


def _cloud_timeout() -> float | None:
    """Read the cloud HTTP timeout bound (seconds) for the SDK client.

    ``MCP_CLOUD_TIMEOUT_SECONDS`` overrides the default 300 s. A value ``<= 0``
    (or one that cannot be parsed) disables the bound, restoring the SDK's
    unlimited behaviour.
    """
    raw = os.getenv(_CLOUD_TIMEOUT_ENV)
    if raw is None or str(raw).strip() == "":
        return _DEFAULT_CLOUD_TIMEOUT
    try:
        value = float(raw)
    except ValueError:
        return _DEFAULT_CLOUD_TIMEOUT
    return value if value > 0 else None


# CellsApi performs an OAuth token fetch in its constructor, so creating one per
# tool call costs an extra round trip (the SDK refreshes the token itself
# afterwards). Clients are cached per thread and per credential set, so a worker
# thread reuses one client (and its token state) across calls. Changing the
# credentials or base URL (including ``run_server`` injecting them) changes the
# key, so a new client is built. Disable with ``MCP_CLOUD_CLIENT_CACHE=0``.
#
# The SDK's ``Configuration`` is a process-wide singleton and normally stores
# the request transport on it, so the first ``base_uri`` would win for every
# later client. Passing our own ``ApiClient`` into ``CellsApi`` avoids that
# shared transport entirely: the cache key (including the base URL) then really
# does isolate clients. The API also exposes no per-request timeout on the
# generated methods, so ``call_api`` is wrapped to inject the configured
# ``_request_timeout``. The process-wide socket timeout is still applied once
# per value change, because the SDK's OAuth refresh creates a fresh, unwrapped
# ApiClient.
_CLIENT_CACHE_ENV = "MCP_CLOUD_CLIENT_CACHE"
_CLIENT_CACHE = threading.local()
_DEFAULT_BASE_URL = "https://api.aspose.cloud"

_TIMEOUT_STATE = {"applied": object()}


def _ensure_default_timeout() -> None:
    """Apply the configured socket timeout only when its value changes.

    ``socket.setdefaulttimeout`` is process-global. Calling it on every tool
    call mutates global state from arbitrary worker threads for no benefit, so
    the value is applied once and re-applied only when the environment changes.
    """
    value = _cloud_timeout()
    if _TIMEOUT_STATE["applied"] == value:
        return
    socket.setdefaulttimeout(value)
    _TIMEOUT_STATE["applied"] = value


def _reset_timeout_state() -> None:
    """Forget the cached timeout value (tests that replace setdefaulttimeout)."""
    _TIMEOUT_STATE["applied"] = object()


def _validated_base_url(base_url: str) -> str:
    """Reject a base URL that would make every cloud call fail obscurely."""
    parsed = urlparse(base_url)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        raise ValueError(
            f"ASPOSE_CLOUD_API_URL must be an absolute http(s) URL, got {base_url!r}.")
    return base_url.rstrip("/")


def _configure_timeout(api_client) -> None:
    """Inject the configured request timeout into the SDK's generated calls.

    The wrapper reads the environment on every call, so changing
    ``MCP_CLOUD_TIMEOUT_SECONDS`` takes effect without rebuilding the client.
    """
    if api_client is None or getattr(api_client, "_mcp_timeout_configured", False):
        return
    original_call_api = api_client.call_api

    def call_api(resource_path, method, *args, **kwargs):
        if kwargs.get("_request_timeout") is None:
            timeout = _cloud_timeout()
            if timeout is not None:
                kwargs["_request_timeout"] = timeout
        return original_call_api(resource_path, method, *args, **kwargs)

    api_client.call_api = call_api
    api_client._mcp_timeout_configured = True


def _transport_for(base_url: str):
    """A private SDK transport for ``base_url`` (host needs a trailing slash).

    The generated request paths are relative (e.g. ``v4.0/cells/...``), so the
    host must end in ``/``. Passing this instance to ``CellsApi`` keeps the
    process-wide ``Configuration`` singleton from deciding the base URL.
    """
    return ApiClient(base_url.rstrip("/") + "/")


def _client_cache_enabled() -> bool:
    raw = os.getenv(_CLIENT_CACHE_ENV)
    if raw is None or not str(raw).strip():
        return True
    return str(raw).strip().lower() not in {"0", "false", "no", "off"}


def _cached_clients() -> dict:
    """This thread's ``(client_id, client_secret, base_url) -> CellsApi`` map."""
    clients = getattr(_CLIENT_CACHE, "clients", None)
    if clients is None:
        clients = {}
        _CLIENT_CACHE.clients = clients
    return clients


def reset_client_cache() -> None:
    """Drop this thread's cached clients (tests, or after changing credentials)."""
    clients = getattr(_CLIENT_CACHE, "clients", None)
    if clients is not None:
        clients.clear()


def get_cells_cloud_client() -> CellsApi:
    client_id = os.getenv("ASPOSE_CLOUD_CLIENT_ID")
    client_secret = os.getenv("ASPOSE_CLOUD_CLIENT_SECRET")
    base_url = os.getenv("ASPOSE_CLOUD_API_URL")
    if base_url is not None and len(base_url.strip()) == 0:
        base_url = None
    if base_url is not None:
        base_url = _validated_base_url(base_url.strip())
    cache_key = (client_id, client_secret, base_url)
    if _client_cache_enabled():
        cached = _cached_clients().get(cache_key)
        if cached is not None:
            return cached
    # The constructor performs the OAuth exchange, so the process-wide socket
    # timeout must be in place before it runs. ``None`` (a non-positive
    # MCP_CLOUD_TIMEOUT_SECONDS) restores the SDK's blocking behaviour.
    _ensure_default_timeout()
    effective_base = base_url or _DEFAULT_BASE_URL
    client = CellsApi(client_id, client_secret, base_uri=effective_base,
                      api_client=_transport_for(effective_base))
    _configure_timeout(client.api_client)
    if _client_cache_enabled():
        _cached_clients()[cache_key] = client
    return client


# Every inline tool takes file content as Base64 text. Decoding is checked: the
# default b64decode silently drops non-alphabet characters, so a data URL, a
# file path or a truncated payload used to be uploaded as corrupt bytes instead
# of failing loudly. The size cap bounds the memory a single request can claim;
# raise it (or set 0 to disable) when working with very large workbooks, and
# keep the Ingress client-max-body-size at least ~4/3 of it.
_INLINE_LIMIT_ENV = "MCP_MAX_INLINE_BYTES"
_DEFAULT_INLINE_LIMIT = 64 * 1024 * 1024


def _max_inline_bytes() -> int:
    """Decoded-byte cap for inline Base64 payloads (0 disables the cap)."""
    raw = os.getenv(_INLINE_LIMIT_ENV)
    if raw is None or not str(raw).strip():
        return _DEFAULT_INLINE_LIMIT
    try:
        value = int(raw)
    except ValueError:
        return _DEFAULT_INLINE_LIMIT
    return value if value > 0 else 0


def decode_base64_payload(payload: str, what: str = "file content") -> bytes:
    """Decode a Base64 argument strictly, rejecting paths, data URLs and garbage.

    Whitespace (including the line wrapping some clients insert) is ignored, and
    a ``data:...;base64,`` prefix is accepted, because those are common ways to
    hand a file to an LLM. Anything else that is not Base64 raises ``ValueError``
    before any cloud call or registry row is created.
    """
    text = (payload or "").strip()
    if text[:5].lower() == "data:" and "," in text:
        text = text.split(",", 1)[1]
    compact = re.sub(r"\s+", "", text)
    if not compact:
        raise ValueError(
            f"{what} is empty; pass Base64-encoded bytes, not a file path.")
    try:
        data = base64.b64decode(compact, validate=True)
    except (binascii.Error, ValueError) as exc:
        raise ValueError(f"{what} is not valid Base64: {exc}") from exc
    limit = _max_inline_bytes()
    if limit and len(data) > limit:
        raise ValueError(
            f"{what} is {len(data)} bytes, which exceeds {_INLINE_LIMIT_ENV}={limit}. "
            f"Use upload_file with MCP_MAX_INLINE_BYTES raised for large files.")
    return data


def num_to_cell(row: int, col: int) -> str:
    """Convert 0-based (row, col) to A1 notation, e.g. (0, 0) -> 'A1', (0, 25) -> 'Z1'."""
    col += 1
    column_name = ""
    while col > 0:
        col -= 1
        column_name = chr(col % 26 + 65) + column_name
        col //= 26
    return f"{column_name}{row + 1}"


def resolve_worksheet_range(structure, worksheet: str | None, _range: str | None) -> tuple[str, str]:
    """Resolve the target (worksheet_name, cell_range) for a text operation.

    Documented semantics shared by every editing tool:
    - ``worksheet`` ``None``/empty -> the first worksheet of the workbook.
    - ``worksheet`` set -> must match a worksheet name exactly; a ``ValueError``
      is raised otherwise so callers get a clear error instead of a silent no-op.
    - ``_range`` provided -> used verbatim.
    - ``_range`` ``None``/empty -> the used range ``A1:<last data cell>`` of the
      resolved worksheet (falls back to ``A1`` for an empty sheet).

    :param structure: parsed workbook-structure JSON (dict with a ``Worksheets`` list).
    :return: ``(worksheet_name, range_string)``.
    """
    worksheets = (structure or {}).get("Worksheets") or []
    if not worksheets:
        raise ValueError("The workbook contains no worksheets to edit.")

    if worksheet:
        matches = [w for w in worksheets if w.get("Name") == worksheet]
        if not matches:
            raise ValueError(f"Worksheet '{worksheet}' was not found in the workbook.")
        target = matches[0]
    else:
        target = worksheets[0]

    sheet_name = target.get("Name")
    if _range:
        return sheet_name, _range

    max_row = target.get("MaxDataRow", -1)
    max_col = target.get("MaxDataColumn", -1)
    if max_row is None or max_col is None or max_row < 0 or max_col < 0:
        return sheet_name, "A1"
    return sheet_name, f"A1:{num_to_cell(max_row, max_col)}"
