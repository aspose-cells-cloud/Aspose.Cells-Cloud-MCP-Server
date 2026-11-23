"""
<copyright company="Aspose" file="core/io.py">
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
import os

from asposecellscloud import DownloadFileRequest, UploadFileRequest

from core import storage
from core.utils.cloud import call_cloud
from core.utils.spreadsheet_util import decode_base64_payload, get_cells_cloud_client

# Cap on the bytes read from a temporary cloud file and returned inline as
# Base64 (downloads and conversions). Keeping the default bounded protects the
# process (and the model's context window); callers that need larger artifacts
# should use get_download_link / the streaming route. ``0`` disables the cap.
_OUTPUT_LIMIT_ENV = "MCP_MAX_OUTPUT_BYTES"
_UPLOAD_LIMIT_ENV = "MCP_MAX_UPLOAD_BYTES"
_DEFAULT_UPLOAD_LIMIT = 64 * 1024 * 1024
_DEFAULT_OUTPUT_LIMIT = 64 * 1024 * 1024


def max_upload_bytes() -> int:
    """Raw-body cap for ``POST /cells/mcp/files`` (0 disables it)."""
    raw = os.getenv(_UPLOAD_LIMIT_ENV)
    if raw is None or not str(raw).strip():
        return _DEFAULT_UPLOAD_LIMIT
    try:
        value = int(raw)
    except ValueError:
        return _DEFAULT_UPLOAD_LIMIT
    return value if value > 0 else 0


def max_output_bytes() -> int:
    """Inline output cap in bytes (0 disables it)."""
    raw = os.getenv(_OUTPUT_LIMIT_ENV)
    if raw is None or not str(raw).strip():
        return _DEFAULT_OUTPUT_LIMIT
    try:
        value = int(raw)
    except ValueError:
        return _DEFAULT_OUTPUT_LIMIT
    return value if value > 0 else 0


# Backwards-compatible private name used by older call sites/tests.
_max_output_bytes = max_output_bytes


def upload_file(file_content_b64string: str, file_name: str | None = None) -> str:
    """Upload raw file bytes (Base64 text) to Aspose Cloud Storage; returns a file uuid.

    The upload request targets the uuid *folder* (:func:`storage.upload_folder`)
    with a part named after ``file_name``, so the file is stored **as its own
    name** directly under the uuid folder: ``<uuid>/report.xlsx`` for an upload
    named ``report.xlsx``, and ``<uuid>/File`` when ``file_name`` is empty — the
    exact location every consumer resolves from the handle. The folder being the
    unique uuid means two uploads sharing a file name never collide.
    """
    # Decode before creating a registry row: an invalid payload must not leave a
    # dangling handle behind (the same reason a failed upload removes its row).
    content = decode_base64_payload(file_content_b64string, "file_content_b64string")
    return upload_file_bytes(content, file_name)


def upload_file_bytes(content: bytes, file_name: str | None = None) -> str:
    """Upload already-decoded bytes (used by the direct HTTP upload route)."""
    object_name = storage.object_name(file_name)
    original_name = os.path.basename(file_name.strip()) if file_name and file_name.strip() else None
    file_uuid = storage.create(original_name=original_name, name=object_name,
                               source="uploaded", size_bytes=len(content))
    request = UploadFileRequest({object_name: content}, storage.upload_folder(file_uuid))
    try:
        call_cloud(get_cells_cloud_client().upload_file, request)
    except Exception:
        storage.remove(file_uuid)  # don't leave a dangling handle for a failed upload
        raise
    return storage.public_id(file_uuid)


def download_file(file_uuid: str) -> str:
    """Download the file identified by ``file_uuid``; returns its content as Base64 text."""
    handle = storage.resolve(file_uuid)  # validate / refresh last-use before downloading
    request = DownloadFileRequest(storage.path_for(handle["folder"], handle["name"]))
    temp_path = call_cloud(get_cells_cloud_client().download_file, request)
    try:
        limit = max_output_bytes()
        # Check the size before reading: a multi-gigabyte artifact must not be
        # buffered into memory just to discover that it exceeds the cap.
        size = os.path.getsize(temp_path)
        if limit and size > limit:
            raise ValueError(
                f"File is {size} bytes, which exceeds {_OUTPUT_LIMIT_ENV}={limit}. "
                "Use get_download_link to fetch it directly instead of inline Base64.")
        with open(temp_path, 'rb') as file:
            file_content = file.read()
        storage.set_size(file_uuid, len(file_content))
        return base64.b64encode(file_content).decode('utf-8')
    finally:
        # Guard against removing a file the client never produced, so a failure to
        # open/read it is not masked by a FileNotFoundError raised in cleanup.
        if os.path.exists(temp_path):
            os.remove(temp_path)
