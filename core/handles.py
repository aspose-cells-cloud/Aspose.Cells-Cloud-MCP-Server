"""
<copyright company="Aspose" file="core/handles.py">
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

Portable, HMAC-signed file handles.

The registry in :mod:`core.storage` is the source of truth for file metadata,
but it is local SQLite: a handle created by one replica is unknown to another
replica unless the database is shared. Signed handles make the metadata travel
with the id, so any replica sharing ``MCP_HANDLE_SECRET`` can resolve the file
from the handle alone.

A signed handle is ``<uuid>.<base64url(payload)>.<base64url(hmac-sha256)>``.
The payload carries only what is needed to address the cloud object and enforce
expiry: uuid, object name, original name, source and ``expires_at``. Signing
covers the encoded payload, so a tampered name (which would redirect reads and
deletes to a different object) is rejected.

Signing is opt-in via ``MCP_SIGNED_HANDLES=1``; when it is off, the server keeps
returning bare uuids and remains registry-backed. Turning it on requires a
secret (``MCP_HANDLE_SECRET``, falling back to ``MCP_DOWNLOAD_SECRET`` and then
the cloud client secret), because accepting unsigned metadata would let a caller
choose any cloud path to read or delete.
"""

import base64
import binascii
import hashlib
import hmac
import json
import os

_ENABLED_ENV = "MCP_SIGNED_HANDLES"
_SECRET_ENV = "MCP_HANDLE_SECRET"
_FALLBACK_SECRET_ENVS = ("MCP_DOWNLOAD_SECRET", "ASPOSE_CLOUD_CLIENT_SECRET")
_VERSION = 1


def enabled() -> bool:
    """Whether new handles are returned in signed form."""
    raw = os.getenv(_ENABLED_ENV)
    if raw is None:
        return False
    return raw.strip().lower() not in {"", "0", "false", "no", "off"}


def _secret() -> bytes | None:
    raw = os.getenv(_SECRET_ENV)
    if raw:
        return raw.encode("utf-8")
    for name in _FALLBACK_SECRET_ENVS:
        raw = os.getenv(name)
        if raw:
            # Keep the derived key distinct from any other use of the same
            # secret (download links derive their own key the same way).
            return hashlib.sha256(f"{raw}|mcp-handle".encode("utf-8")).digest()
    return None


def configuration_problem() -> str | None:
    """Readiness message when signed handles are enabled without a secret."""
    if enabled() and _secret() is None:
        return (f"{_ENABLED_ENV} is enabled but no signing secret is configured; "
                f"set {_SECRET_ENV} (or MCP_DOWNLOAD_SECRET / "
                "ASPOSE_CLOUD_CLIENT_SECRET).")
    return None


def _b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _b64url_decode(text: str) -> bytes:
    padding = "=" * (-len(text) % 4)
    return base64.urlsafe_b64decode(text + padding)


def _sign(body: str, secret: bytes) -> str:
    return _b64url(hmac.new(secret, body.encode("ascii"), hashlib.sha256).digest())


def _signature_matches(signature: str, expected: str) -> bool:
    """Constant-time compare that treats non-ASCII input as a plain mismatch."""
    try:
        return hmac.compare_digest(signature, expected)
    except TypeError:
        return False


def encode(handle: dict) -> str:
    """Return the signed form of a resolved handle dict.

    Raises ``RuntimeError`` when signing is enabled but unconfigured: silently
    falling back to a bare uuid would look like it worked while still tying the
    caller to one replica's registry.
    """
    secret = _secret()
    if secret is None:
        raise RuntimeError(
            f"Cannot sign file handles: set {_SECRET_ENV} "
            "(or MCP_DOWNLOAD_SECRET / ASPOSE_CLOUD_CLIENT_SECRET).")
    uuid = handle["uuid"]
    payload = {
        "v": _VERSION,
        "u": uuid,
        "n": handle.get("name") or "File",
        "o": handle.get("original_name"),
        "s": handle.get("source"),
        "e": handle.get("expires_at"),
    }
    body = _b64url(json.dumps(payload, separators=(",", ":"), sort_keys=True).encode("utf-8"))
    return f"{uuid}.{body}.{_sign(body, secret)}"


def decode(token: str) -> dict:
    """Verify a signed handle and return the handle dict it carries.

    Raises ``ValueError`` for any malformed, tampered or unconfigured handle.
    """
    secret = _secret()
    if secret is None:
        raise ValueError("Signed file handles are not configured on this server.")
    parts = token.split(".")
    if len(parts) != 3 or not parts[0] or not parts[1] or not parts[2]:
        raise ValueError("Malformed file handle.")
    uuid, body, signature = parts
    if not _signature_matches(signature, _sign(body, secret)):
        raise ValueError("Invalid file handle signature.")
    try:
        payload = json.loads(_b64url_decode(body))
    except (binascii.Error, ValueError, json.JSONDecodeError) as exc:
        raise ValueError("Malformed file handle payload.") from exc
    if not isinstance(payload, dict) or payload.get("v") != _VERSION:
        raise ValueError("Unsupported file handle version.")
    if payload.get("u") != uuid:
        raise ValueError("File handle uuid does not match its payload.")
    name = payload.get("n")
    expires = payload.get("e")
    if not isinstance(name, str) or not name or "/" in name or "\\" in name:
        raise ValueError("Malformed file handle payload.")
    if expires is not None and not isinstance(expires, int):
        raise ValueError("Malformed file handle payload.")
    original_name = payload.get("o")
    source = payload.get("s")
    if original_name is not None and not isinstance(original_name, str):
        raise ValueError("Malformed file handle payload.")
    if source is not None and not isinstance(source, str):
        raise ValueError("Malformed file handle payload.")
    return {
        "uuid": uuid,
        "folder": uuid,
        "name": name,
        "original_name": original_name,
        "source": source,
        "status": "ready",
        "created_at": None,
        "last_used_at": None,
        "expires_at": expires,
        "size_bytes": None,
    }
