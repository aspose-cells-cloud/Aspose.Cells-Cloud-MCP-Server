"""
<copyright company="Aspose" file="core/files.py">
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

File lifecycle and streaming-download support.

The registry (``core.storage``) records every handle this server creates, so
the server can answer "what is stored?", "how big is it?", "when does it
expire?" and "delete it" without scanning cloud storage. TTL alone only made a
handle stop resolving; the tools here also remove the paid-for cloud object.

Downloads are addressed by a short-lived HMAC token rather than the bare uuid,
so a URL can be pasted into a browser (which cannot send an API-key header)
without making the uuid a permanent credential. ``MCP_DOWNLOAD_SECRET`` keys
the token; when it is unset the token is derived from the client secret, so all
replicas sharing credentials mint compatible links.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import mimetypes
import os
import time
from urllib.parse import quote

from asposecellscloud import DeleteFileRequest, DownloadFileRequest

from core import storage
from core.utils.cloud import call_cloud
from core.utils.spreadsheet_util import get_cells_cloud_client

_DOWNLOAD_SECRET_ENV = "MCP_DOWNLOAD_SECRET"
_PUBLIC_BASE_URL_ENV = "MCP_PUBLIC_BASE_URL"
_DEFAULT_LINK_TTL = 300
_MIN_LINK_TTL = 30
_MAX_LINK_TTL = 86400


def _status_of(exc: BaseException) -> int | None:
    try:
        status = getattr(exc, "status", None)
        return int(status) if status is not None else None
    except (TypeError, ValueError):
        return None


def _is_not_found(exc: BaseException) -> bool:
    return _status_of(exc) == 404


def delete_cloud_handle(handle: dict) -> None:
    """Delete the cloud object a handle points at (raises on failure).

    ``404`` is treated as success: the object is already gone, which is the
    desired end state and lets the caller remove the local row.
    """
    request = DeleteFileRequest(storage.path_for(handle["folder"], handle["name"]))
    try:
        call_cloud(get_cells_cloud_client().delete_file, request)
    except Exception as exc:
        if _is_not_found(exc):
            return
        raise


def _cleanup_cloud_handle(handle: dict) -> None:
    """Best-effort handler used by opportunistic registry GC.

    Skips entirely when credentials are absent so importing this module (for
    tests or tooling) never causes an outbound call.
    """
    if not (os.getenv("ASPOSE_CLOUD_CLIENT_ID") and os.getenv("ASPOSE_CLOUD_CLIENT_SECRET")):
        return
    delete_cloud_handle(handle)


# From here on, opportunistic TTL GC removes the cloud object before the row.
storage.set_expired_handler(_cleanup_cloud_handle)


def _public(handle: dict) -> dict:
    return {
        "file_uuid": storage.public_id(handle),
        "original_name": handle.get("original_name"),
        "name": handle.get("name"),
        "source": handle.get("source"),
        "size_bytes": handle.get("size_bytes"),
        "created_at": handle.get("created_at"),
        "last_used_at": handle.get("last_used_at"),
        "expires_at": handle.get("expires_at"),
    }


def list_stored_files(limit: int = 50, offset: int = 0) -> dict:
    """Page through ready file handles, newest first."""
    limit = 50 if limit is None else int(limit)
    offset = 0 if offset is None else int(offset)
    if limit < 1 or limit > 500:
        raise ValueError("limit must be between 1 and 500.")
    if offset < 0:
        raise ValueError("offset must be zero or greater.")
    handles = storage.list_files(limit=limit, offset=offset)
    return {"count": len(handles), "offset": offset, "limit": limit,
            "files": [_public(h) for h in handles]}


def get_file_info(file_uuid: str) -> dict:
    """Describe one handle, including whether it has expired and a link."""
    handle = storage.get(file_uuid)
    if handle is None:
        raise ValueError(f"Unknown file uuid: {file_uuid}")
    now = int(time.time())
    info = _public(handle)
    info["status"] = handle.get("status")
    info["expired"] = bool(handle.get("expires_at") is not None
                           and handle["expires_at"] <= now)
    if handle.get("status") == "ready" and not info["expired"]:
        info["download_url"] = download_url(storage.public_id(handle))
    return info


def delete_file(file_uuid: str, confirm: bool = False) -> dict:
    """Delete a stored file locally and in cloud storage.

    ``confirm`` must be true: deletion is irreversible and should never be the
    default action of an agent that merely listed a handle. The local row is
    kept when the cloud delete fails for a reason other than 404, so the caller
    can retry instead of losing track of an object still being billed.
    """
    if not confirm:
        raise ValueError(
            "Refusing to delete without confirmation. Pass confirm=true to delete "
            f"file_uuid {file_uuid!r} from cloud storage and the registry.")
    handle = storage.get(file_uuid)
    if handle is None:
        raise ValueError(f"Unknown file uuid: {file_uuid}")
    delete_cloud_handle(handle)
    storage.remove(file_uuid)
    return {"deleted": True, "file_uuid": storage.public_id(handle),
            "original_name": handle.get("original_name"),
            "size_bytes": handle.get("size_bytes")}


def cleanup_expired(dry_run: bool = True) -> dict:
    """Delete expired handles and their cloud objects (dry-run by default)."""
    expired = storage.find_expired()
    if dry_run:
        return {"dry_run": True, "count": len(expired),
                "files": [_public(h) for h in expired]}
    deleted, failed = [], []
    for handle in expired:
        try:
            delete_cloud_handle(handle)
        except Exception as exc:
            failed.append({"file_uuid": handle["uuid"],
                           "error": f"{type(exc).__name__}: {exc}"})
            continue
        storage.remove(handle["uuid"])
        deleted.append(handle["uuid"])
    return {"dry_run": False, "deleted": len(deleted), "failed": len(failed),
            "file_uuids": deleted, "errors": failed}


def _secret() -> bytes:
    secret = os.getenv(_DOWNLOAD_SECRET_ENV)
    if secret:
        return secret.encode("utf-8")
    client_secret = os.getenv("ASPOSE_CLOUD_CLIENT_SECRET")
    if client_secret:
        return hashlib.sha256(f"{client_secret}|mcp-download".encode("utf-8")).digest()
    raise RuntimeError(
        "Download links are not configured: set MCP_DOWNLOAD_SECRET "
        "(or configure ASPOSE_CLOUD_CLIENT_SECRET).")


def _constant_time_equal(left: str, right: str) -> bool:
    """``hmac.compare_digest`` for untrusted strings.

    ``compare_digest`` rejects non-ASCII ``str`` input with ``TypeError``. A
    non-ASCII signature or uuid can never match a token minted by this server,
    so report a plain mismatch instead of letting the TypeError become a 500.
    """
    try:
        return hmac.compare_digest(left, right)
    except TypeError:
        return False


def _b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _b64url_decode(text: str) -> bytes:
    padding = "=" * (-len(text) % 4)
    return base64.urlsafe_b64decode(text + padding)


def make_download_token(file_uuid: str, ttl_seconds: int = _DEFAULT_LINK_TTL,
                        now: int | None = None) -> tuple[str, int]:
    """Mint ``(token, expires_at)`` for one file uuid."""
    ttl = max(_MIN_LINK_TTL, min(_MAX_LINK_TTL, int(ttl_seconds)))
    expires = (int(time.time()) if now is None else int(now)) + ttl
    payload = json.dumps({"u": file_uuid, "exp": expires}, separators=(",", ":"),
                         sort_keys=True).encode("utf-8")
    body = _b64url(payload)
    signature = hmac.new(_secret(), body.encode("ascii"), hashlib.sha256).hexdigest()
    return f"{body}.{signature}", expires


def verify_download_token(token: str, expected_uuid: str | None = None,
                          now: int | None = None) -> str:
    """Return the uuid carried by a valid, unexpired token; raise ``ValueError``."""
    if not token or "." not in token:
        raise ValueError("Malformed download token.")
    body, signature = token.rsplit(".", 1)
    expected_signature = hmac.new(_secret(), body.encode("ascii"), hashlib.sha256).hexdigest()
    if not _constant_time_equal(signature, expected_signature):
        raise ValueError("Invalid download token signature.")
    try:
        payload = json.loads(_b64url_decode(body))
    except (ValueError, json.JSONDecodeError) as exc:
        raise ValueError("Malformed download token payload.") from exc
    file_uuid = payload.get("u")
    expires = payload.get("exp")
    if not isinstance(file_uuid, str) or not isinstance(expires, int):
        raise ValueError("Malformed download token payload.")
    if expected_uuid is not None and not _constant_time_equal(file_uuid, expected_uuid):
        raise ValueError("Download token does not match the requested file.")
    current = int(time.time()) if now is None else int(now)
    if current > expires:
        raise ValueError("Download token has expired.")
    return file_uuid


def download_url(file_uuid: str, ttl_seconds: int = _DEFAULT_LINK_TTL) -> str:
    """Short-lived URL for the streaming download route (absolute if configured)."""
    token, _ = make_download_token(file_uuid, ttl_seconds)
    path = f"/cells/mcp/files/{quote(file_uuid, safe='')}?token={quote(token, safe='')}"
    base = (os.getenv(_PUBLIC_BASE_URL_ENV) or "").strip().rstrip("/")
    return f"{base}{path}" if base else path


def get_download_link(file_uuid: str, ttl_seconds: int = _DEFAULT_LINK_TTL) -> dict:
    """Validate a handle and return a short-lived direct-download URL."""
    handle = storage.resolve(file_uuid)  # unknown/expired/allocation-not-committed -> ValueError
    # Carry the portable (signed) id, so a different replica can resolve it.
    public = storage.public_id(handle)
    token, expires = make_download_token(public, ttl_seconds)
    path = f"/cells/mcp/files/{quote(public, safe='')}?token={quote(token, safe='')}"
    base = (os.getenv(_PUBLIC_BASE_URL_ENV) or "").strip().rstrip("/")
    return {
        "file_uuid": public,
        "url": f"{base}{path}" if base else path,
        "expires_at": expires,
        "expires_in_seconds": max(0, expires - int(time.time())),
    }


def download_to_temp(handle: dict) -> str:
    """Download a handle's bytes to a temporary file and return its path."""
    request = DownloadFileRequest(storage.path_for(handle["folder"], handle["name"]))
    return call_cloud(get_cells_cloud_client().download_file, request)


def media_type_for(handle: dict) -> str:
    filename = handle.get("original_name") or handle.get("name") or ""
    guessed, _ = mimetypes.guess_type(filename)
    return guessed or "application/octet-stream"


def download_filename(handle: dict) -> str:
    return (handle.get("original_name") or handle.get("name") or handle["uuid"]).strip()
