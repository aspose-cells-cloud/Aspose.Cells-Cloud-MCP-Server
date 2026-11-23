"""
<copyright company="Aspose" file="mcp_server.py">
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

import logging
import os
import re
from pathlib import Path

from fastmcp import FastMCP
from mcp.types import ToolAnnotations
from starlette.background import BackgroundTask
from starlette.middleware import Middleware
from starlette.responses import FileResponse, HTMLResponse, JSONResponse, PlainTextResponse

import core.auth
import core.batch
import core.convert
import core.edit
import core.files
import core.formats
import core.handles
import core.io
import core.management
import core.observability
import core.read
import core.storage

mcp = FastMCP('Aspose.Cells Cloud MCP Server')
# Counters for every tool call; rendered by /cells/mcp/metrics. Added once at
# import time so both run_server() and embedded ASGI hosts are instrumented.
mcp.add_middleware(core.observability.ToolMetricsMiddleware())

# Single source of truth for the server version (used by /cells/mcp/version and tests).
__version__ = "26.11.1"

# Read-only tools advertise the MCP hint so clients can tell discovery/download
# from the editing tools (which keep the spec defaults: not read-only, open-world).
_READ_ONLY = ToolAnnotations(readOnlyHint=True)


def _mask_secret(value: str | None) -> str:
    """Return a masked view of a credential for safe logging (never log the raw value)."""
    if not value:
        return '<unset>'
    if len(value) <= 8:
        return '****'
    return f"{value[:2]}****{value[-2:]}"


def _setup_logging():
    level = os.getenv('LOG_LEVEL', '')
    logging.basicConfig(level=getattr(logging, level, logging.INFO), format='%(asctime)s - %(levelname)s - %(message)s')
    return logging.getLogger('mcp')

_TOOLS_REGISTERED = False


def register_tools() -> None:
    """Register every tool exactly once (import time, and idempotently at startup).

    FastMCP warns once per tool when the same name is registered twice, so the
    guard lets ``run_server`` keep its defensive call without duplicate warnings when the
    module has already registered the tools on import (which is also what makes
    ``mcp`` usable by tooling such as ``fastmcp dev``).
    """
    global _TOOLS_REGISTERED
    if _TOOLS_REGISTERED:
        return

    @mcp.tool(annotations=_READ_ONLY,
              description="List every file format this server can read (load), with name, extension and notes. "
                          "Check it before uploading a non-XLSX/XLS input such as CSV, JSON, XML, ODS or TXT.")
    def list_supported_load_formats():
        """
        Lists all supported load (read) formats and their metadata.
        :return: Return your actual list of Aspose supported load formats here
        """
        return core.formats.list_supported_load_formats()

    @mcp.tool(annotations=_READ_ONLY,
              description="List every output format this server can write (save/convert), with name, extension and notes. "
                          "Check it before passing target_format, or when a requested format may be unsupported.")
    def list_supported_save_formats():
        """
        Lists all supported save formats and their metadata.
        :return: Return your actual list of Aspose supported formats here
        """
        return core.formats.list_supported_save_formats()

    @mcp.tool(description="Upload file content (provided as a Base64 string) to Aspose Cloud Storage and return a file_uuid. The file is stored in its own uuid folder: when file_name is given the file keeps that name (folder = uuid, name = file_name, e.g. <uuid>/report.xlsx); when file_name is empty a default name is used. Later calls address the file via the returned file_uuid regardless of the name.")
    def upload_file(file_content_b64string: str, file_name: str = None):
        """
        Uploads a file to Aspose Cloud Storage using Base64 encoded content.

        Use this tool when you have file data (e.g., from a conversion result or user upload)
        and need to persist it to the cloud.

        Parameters:
        - file_content_b64string: The content of the file encoded as a Base64 string. Do not pass a file path here.
        - file_name: Optional original file name; when provided the file is created under this name inside its uuid folder, otherwise a default name is used.

        Returns:
        - The file_uuid assigned to the uploaded file.
         """
        return core.io.upload_file(file_content_b64string, file_name)

    @mcp.tool(annotations=_READ_ONLY, description="Download the file identified by the given file_uuid and return its contents as a Base64-encoded string.",)
    def download_file(file_uuid: str):
        """
        Download the file identified by the given file_uuid and return its contents as a Base64-encoded string.

        Parameters:
        - file_uuid: The unique identifier of the document.

        Returns:
        - The content of the file encoded as a Base64 string.
         """
        return core.io.download_file(file_uuid)

    @mcp.tool(description="Convert a spreadsheet in Aspose Cloud Storage to a different format (e.g., XLSX to PDF) and save it as a new file.")
    def save_spreadsheet_as( file_uuid :str, target_format:str):
        """
         Converts a source spreadsheet to a specified format and saves it to a new path.

         Parameters:
         - file_uuid: The unique identifier of the document.
         - target_format: The desired output format (e.g., 'PDF', 'CSV', 'XLSX').
        Returns:
        - The file_uuid of the converted file.
         """
        return core.convert.save_spreadsheet_as(file_uuid,target_format)

    @mcp.tool(
        annotations=_READ_ONLY,
        description="Extract a stored workbook's full structure as JSON: worksheets, tables (with column formulas), "
                    "pivot tables, charts and shape coordinates. Use it to inspect a workbook before editing or converting.")
    def get_structure_with_file_uuid(file_uuid: str)->str:
        """
        Structurally convert the core metadata, worksheets, tables, pivot tables, charts, shapes, and other information of an Excel workbook into a JObject type JSON object, for scenarios such as data export, API responses, and log recording.
        Parameters:
         - file_uuid: The unique identifier of the document.
        Returns:
        - The spreadsheet structure.Standard JObject JSON object containing hierarchical structured data: workbook root information, worksheet collection, and nested sub-modules of tables (with column formulas), pivot tables, charts and shape coordinate attributes. Redundant empty nodes are automatically omitted.
         """
        return core.management.get_structure_with_file_uuid(file_uuid)

    @mcp.tool(
        annotations=_READ_ONLY,
        description="Extract the full structure of a Base64 spreadsheet as JSON: worksheets, tables (with column formulas), "
                    "pivot tables, charts and shape coordinates. Use it to inspect a workbook before editing or converting.")
    def get_spreadsheet_structure(spreadsheet_b64string: str) -> str:
        """
        Structurally convert the core metadata, worksheets, tables, pivot tables, charts, shapes, and other information of an Excel workbook into a JObject type JSON object, for scenarios such as data export, API responses, and log recording.
        Parameters:
         - spreadsheet_b64string: The content of the Spreadsheet file (e.g., .xlsx, .ods, .txt, .json, .xml, .xls, and so on) encoded as a Base64 string.
                          Note: Do not pass a file path; the file content must be read and encoded first.
        Returns:
        - The spreadsheet structure.Standard JObject JSON object containing hierarchical structured data: workbook root information, worksheet collection, and nested sub-modules of tables (with column formulas), pivot tables, charts and shape coordinate attributes. Redundant empty nodes are automatically omitted.
         """
        return core.management.get_spreadsheet_structure(spreadsheet_b64string)

    @mcp.tool(
        description="Save a stored spreadsheet to target_format with a page-fit mode: "
                    "NoScaling, FitSheetOnOnePage, or FitAllColumnsOnOnePage. "
                    "FitAllRowsOnOnePage is unsupported and returns an error; a mode the target format "
                    "cannot honor also fails instead of being silently ignored. Returns the new file_uuid.")
    def save_spreadsheet_as_with_scaling_mode(file_uuid:str ,target_format:str, scaling_mode:str ):
        """
        Converts a source spreadsheet to a specified format and saves it to a new path,
        enforcing a print-scaling mode (NoScaling, FitSheetOnOnePage, FitAllColumnsOnOnePage).
        FitAllRowsOnOnePage is rejected: no Aspose.Cells save-options model supports it.
        """
        return core.convert.save_spreadsheet_as_with_scaling_mode(file_uuid, target_format, scaling_mode)
    @mcp.tool(description="This tool saves spreadsheet data in a specified format and applies custom save options. It allows users to precisely control the behavior of the output file through a JSON object, such as setting passwords, optimizing output, or adjusting rendering properties.")
    def save_spreadsheet_as_with_save_options_json_data( file_uuid :str, target_format:str,save_options_json_data :str):
        """
         Converts a source spreadsheet to a specified format and saves it to a new path. It allows users to precisely control the behavior of the output file through a JSON object, such as setting passwords, optimizing output, or adjusting rendering properties.

         Parameters:
         - file_uuid: The unique identifier of the document.
         - target_format: The desired output format (e.g., 'PDF', 'CSV', 'XLSX').
         - save_options_json_data: A JSON-formatted string used to define the specific options for the save operation. For example, you can specify the output format, password protection, whether to embed all fonts, and so on.
        Returns:
        - The file_uuid of the converted file.
         """
        return core.convert.save_spreadsheet_as_with_save_options_json_data(file_uuid,target_format,save_options_json_data)
    @mcp.tool(description=(
        "Convert inline spreadsheet content (Base64) to format and return the result as a Base64 string. "
        "Pass the content in spreadsheet_b64string; input may be XLSX, XLS, ODS, CSV, JSON or XML. "
        "format may be PDF, CSV, JSON, HTML, XLSX, ODS, XPS and others. "
        "`ods_b64string` is accepted as a deprecated alias for `spreadsheet_b64string`."))
    def convert(format: str, spreadsheet_b64string: str = None, ods_b64string: str = None):
        """Convert Base64 content to one target format; see the tool description."""
        content = spreadsheet_b64string if spreadsheet_b64string not in (None, "") else ods_b64string
        return core.convert.convert_b64(content, format)

    @mcp.tool(description=(
        "Edit text in a stored workbook (file_uuid) in one call. "
        "operation is required; pass only the arguments that operation uses. "
        "Operations: trim | trim_leading | trim_trailing (trim_text, default ' '); "
        "remove_extra_line_breaks | remove_all_line_breaks; "
        "word_case (word_case_type=UpperCase|LowerCase|TitleCase|SentenceCase|ToggleCase); "
        "remove_non_printing_characters | remove_text_characters | remove_numeric_characters | "
        "remove_symbols | remove_punctuation_marks; "
        "remove_custom_characters (custom_characters, case_sensitive); "
        "remove_first_n_characters | remove_last_n_characters (number>=1); "
        "remove_before_text | remove_after_text (text, case_sensitive); "
        "add_text_at_head | add_text_at_tail (text); "
        "add_text_before_text | add_text_after_text (text, select_text); "
        "convert_number_to_text; convert_line_break_to_text (target_text). "
        "Targets the first worksheet's used range unless worksheet and/or range (A1 notation) are given. "
        "Legacy operation names trim_text/trim_text_from_leading/trim_text_from_trailing are accepted. "
        "Returns true on success."))
    def edit_text(file_uuid: str, operation: str, worksheet: str = None,
                  range: str = None, _range: str = None, text: str = None,
                  select_text: str = None, target_text: str = None,
                  custom_characters: str = None, number: int = None,
                  case_sensitive: bool = False, word_case_type: str = 'UpperCase',
                  trim_text: str = ' ') -> bool:
        """Run one of the 22 text edits by name; see the tool description."""
        return core.edit.edit_text(
            file_uuid, operation, worksheet=worksheet, range=range, _range=_range,
            text=text, select_text=select_text, target_text=target_text,
            custom_characters=custom_characters, number=number,
            case_sensitive=case_sensitive, word_case_type=word_case_type,
            trim_characters=trim_text)

    @mcp.tool(annotations=_READ_ONLY,
              description="List files stored by this server, newest first, with name, size, source, timestamps and expiry. Page with limit/offset.")
    def list_files(limit: int = 50, offset: int = 0):
        """List ready file handles; use this before deleting or reusing a file."""
        return core.files.list_stored_files(limit, offset)

    @mcp.tool(annotations=_READ_ONLY,
              description="Return metadata for one file_uuid (name, size, source, timestamps, expiry) plus a short-lived direct-download URL when the file is usable.")
    def get_file_info(file_uuid: str):
        """Describe one stored file and, when usable, mint a download link."""
        return core.files.get_file_info(file_uuid)

    @mcp.tool(annotations=ToolAnnotations(destructiveHint=True),
              description="Permanently delete a stored file from Aspose Cloud Storage and the local registry. Requires confirm=true; the uuid stops resolving.")
    def delete_file(file_uuid: str, confirm: bool = False):
        """Delete a file and its cloud object (confirmation required)."""
        return core.files.delete_file(file_uuid, confirm)

    @mcp.tool(annotations=ToolAnnotations(destructiveHint=True),
              description="Delete files whose TTL has expired, including their cloud objects. Dry-run by default; pass dry_run=false to actually delete.")
    def cleanup_expired(dry_run: bool = True):
        """Remove expired handles and their paid-for cloud storage objects."""
        return core.files.cleanup_expired(dry_run)

    @mcp.tool(annotations=_READ_ONLY,
              description="Return a short-lived direct-download URL for a stored file, for artifacts too large to return inline as Base64.")
    def get_download_link(file_uuid: str, ttl_seconds: int = 300):
        """Mint an HMAC-signed, expiring download URL for one file."""
        return core.files.get_download_link(file_uuid, ttl_seconds)

    @mcp.tool(annotations=_READ_ONLY,
              description="Read the populated cells of a range from a stored workbook as JSON. "
                          "worksheet defaults to the first sheet; range (A1 notation, e.g. 'A1:D20') defaults "
                          "to that sheet's used range. Returns a sparse 'cells' list (0-based row/column, "
                          "value, formula, type) plus a dense 'grid' of values when small enough. "
                          "Ranges over 50000 populated cells fail with a 'narrow the range' error.")
    def read_range(file_uuid: str, worksheet: str = None, range: str = None):
        """Read a cell range (values/formulas) from a stored workbook."""
        return core.read.read_range(file_uuid, worksheet, range)

    @mcp.tool(annotations=_READ_ONLY,
              description="Summarize a stored workbook without the full structure payload: worksheet names, "
                          "used range, row/column counts and counts of tables, charts, pivot tables, shapes, "
                          "merged cells and other objects. Use it before read_range or an edit.")
    def get_worksheet_summary(file_uuid: str):
        """Compact worksheet inventory for one stored file."""
        return core.read.summarize_workbook(file_uuid)

    @mcp.tool(annotations=_READ_ONLY,
              description="List the named conversion presets (format plus page setup, such as 'pdf-one-page' "
                          "or 'xps-fit-columns'), with the format and scaling mode each applies.")
    def list_conversion_presets():
        """Discovery for convert_with_preset."""
        return core.convert.list_conversion_presets()

    @mcp.tool(description="Save a stored workbook using a named conversion preset (see list_conversion_presets), "
                          "for example preset='pdf-one-page'. Page-setup presets fail loudly when the target format "
                          "cannot honour the mode. Returns the new file_uuid.")
    def convert_with_preset(file_uuid: str, preset: str):
        """Preset-based save-as for one stored workbook."""
        return core.convert.convert_with_preset(file_uuid, preset)

    @mcp.tool(description="Queue several operations as one background batch and return a batch_id immediately. "
                          "operations is a list of objects: "
                          "{operation:'convert', file_uuid, target_format|preset}; "
                          "{operation:'read_range', file_uuid, worksheet?, range?}; "
                          "{operation:'summary', file_uuid}. "
                          "Operations run on a bounded worker pool; poll get_batch for progress and results. "
                          "Batch state is in-process and expires; re-run rather than relying on old batch ids.")
    def submit_batch(operations: list[dict]):
        """Start a background batch job."""
        return core.batch.submit_batch(operations)

    @mcp.tool(annotations=_READ_ONLY,
              description="Poll a batch submitted with submit_batch: status (queued|running|completed|failed), "
                          "counts, and per-operation result or error. Finished batches expire; an unknown id "
                          "means it was lost on restart or aged out.")
    def get_batch(batch_id: str):
        """Progress and results for one batch job."""
        return core.batch.get_batch(batch_id)

    _TOOLS_REGISTERED = True
    register_resources()


_RESOURCES_REGISTERED = False


def register_resources() -> None:
    """Expose stored files as read-only MCP resources (idempotent).

    Resources let a client discover state without spending a tool call: the
    collection URI lists stored files, and the template URI returns one file's
    metadata (including a short-lived download link). Only registry metadata is
    exposed — never workbook contents — so subscribing to a resource cannot pull
    a large payload into the client by accident.
    """
    global _RESOURCES_REGISTERED
    if _RESOURCES_REGISTERED:
        return

    @mcp.resource("cells-mcp://files", name="stored-files", mime_type="application/json",
                  description="Files currently stored by this server, newest first, with metadata and expiry.")
    def stored_files() -> dict:
        return core.files.list_stored_files(limit=200, offset=0)

    @mcp.resource("cells-mcp://files/{file_uuid}", name="stored-file",
                  mime_type="application/json",
                  description="Metadata for one stored file, plus a short-lived direct-download link when usable.")
    def stored_file(file_uuid: str) -> dict:
        return core.files.get_file_info(file_uuid)

    _RESOURCES_REGISTERED = True


def run_server(transport: str | None=None, host: str='0.0.0.0', port: int=8080, path: str='/mcp',
               client_id: str | None=None, client_secret: str | None=None) -> None:
    logger = _setup_logging()
    register_tools()
    tr = (transport or os.getenv('MCP_TRANSPORT') or os.getenv('TRANSPORT') or 'stdio').strip().lower()
    if client_id is not None and client_secret is not None:
        os.environ['ASPOSE_CLOUD_CLIENT_ID'] = client_id
        os.environ['ASPOSE_CLOUD_CLIENT_SECRET'] = client_secret
    # Never log raw credentials; only masked values.
    logger.info('Cloud credentials configured: client_id=%s client_secret=%s',
                _mask_secret(os.getenv('ASPOSE_CLOUD_CLIENT_ID')),
                _mask_secret(os.getenv('ASPOSE_CLOUD_CLIENT_SECRET')))

    host_env = (os.getenv('MCP_HOST') or os.getenv('HOST') or host)
    port_env = int(os.getenv('MCP_PORT') or os.getenv('PORT') or port)
    path_http_env = (os.getenv('MCP_PATH') or path)
    path_sse_env = (os.getenv('MCP_SSE_PATH') or '/sse')
    logger.info('Starting Aspose.Cells Cloud MCP Server (FastMCP)...')
    logger.info('Transport: %s', tr)
    if tr in {'streamable-http', 'sse'}:
        path_for_tr = path_sse_env if tr == 'sse' else path_http_env
        mode = core.auth.auth_mode()
        if mode == 'apikey':
            if core.auth.configured_key_hashes():
                logger.info('HTTP API-key authentication is enabled (%d key hash(es) configured).',
                            len(core.auth.configured_key_hashes()))
            else:
                logger.error('%s=apikey but %s has no valid SHA-256 key hashes; '
                             'every protected request will be rejected.',
                             core.auth.AUTH_MODE_ENV, core.auth.API_KEY_HASHES_ENV)
        else:
            logger.warning('No HTTP authentication configured — endpoints are open '
                           '(anonymous access). Set %s=apikey for public deployments.',
                           core.auth.AUTH_MODE_ENV)
        logger.info('Listening on http://%s:%s%s (%s)', host_env, port_env, path_for_tr, tr)
        mcp.run(transport=tr, host=host_env, port=port_env, path=path_for_tr,
                middleware=[Middleware(core.auth.AuthAndLimitMiddleware)])
    else:
        mcp.run(transport='stdio')

# These four routes use a fixed /cells/mcp prefix rather than MCP_PATH: the
# shipped Ingresses forward /cells/mcp without rewriting, and Kubernetes probes
# hit the pod directly, so the deployment manifests and tests
# (tests/test_manifests.py, tests/server/test_http_endpoints.py) must use these
# exact paths. `/health` is liveness (process is up, independent of config);
# `/ready` additionally verifies the credentials are present, so a Secret wiring
# mistake keeps the pod out of the Service instead of failing every tool call.
@mcp.custom_route("/cells/mcp/health", methods=["GET"])
async def health_check(request):
    return JSONResponse({"status": "ok"})


@mcp.custom_route("/cells/mcp/ready", methods=["GET"])
async def readiness_check(request):
    missing = [name for name in ('ASPOSE_CLOUD_CLIENT_ID', 'ASPOSE_CLOUD_CLIENT_SECRET')
               if not os.getenv(name)]
    if missing:
        return JSONResponse({"status": "error", "missing": missing}, status_code=503)
    auth_problem = core.auth.readiness_problem()
    if auth_problem:
        return JSONResponse({"status": "error", **auth_problem}, status_code=503)
    handle_problem = core.handles.configuration_problem()
    if handle_problem:
        return JSONResponse({"status": "error", "error": handle_problem}, status_code=503)
    return JSONResponse({"status": "ok"})


@mcp.custom_route("/cells/mcp/version", methods=["GET"])
async def version(request):
    return JSONResponse({"version": __version__})


@mcp.custom_route("/cells/mcp/metrics", methods=["GET"])
async def metrics(request):
    """Prometheus text exposition of in-process tool/HTTP counters."""
    return PlainTextResponse(core.observability.render_prometheus(),
                             media_type="text/plain; version=0.0.4; charset=utf-8")


def _remove_quietly(path: str) -> None:
    try:
        os.remove(path)
    except OSError:
        pass


@mcp.custom_route("/cells/mcp/files", methods=["POST"])
async def upload_bytes(request):
    """Direct binary upload: body is the file, ``X-File-Name`` names it.

    Avoids Base64 inflation for large inputs (curl: ``--data-binary @book.xlsx``).
    Returns the same ``file_uuid`` every other tool consumes.
    """
    limit = core.io.max_upload_bytes()
    declared = request.headers.get("content-length")
    if limit and declared and declared.isdigit() and int(declared) > limit:
        return JSONResponse({"error": "file too large", "limit_bytes": limit}, status_code=413)
    # Stream the body and abort as soon as the cap is crossed. Reading it in one
    # ``await request.body()`` (the previous behaviour) buffered the whole upload
    # before the size check, so a chunked request with no Content-Length could
    # exhaust memory despite the cap.
    chunks: list[bytes] = []
    total = 0
    async for chunk in request.stream():
        total += len(chunk)
        if limit and total > limit:
            return JSONResponse({"error": "file too large", "limit_bytes": limit}, status_code=413)
        chunks.append(chunk)
    body = b"".join(chunks)
    if not body:
        return JSONResponse({"error": "empty body; send the file bytes"}, status_code=400)
    decision = core.auth.consume_bytes(core.auth.current_identity(), total)
    if not decision.allowed:
        core.observability.record_rejection("quota_exceeded")
        return JSONResponse(
            {"error": "quota_exceeded",
             "detail": "Daily byte quota exhausted; retry after midnight UTC."},
            status_code=429, headers={"retry-after": str(decision.retry_after)})
    try:
        file_uuid = core.io.upload_file_bytes(body, request.headers.get("x-file-name"))
    except Exception as exc:
        return JSONResponse({"error": "upload failed", "detail": str(exc)}, status_code=502)
    return JSONResponse({"file_uuid": file_uuid, "size_bytes": total}, status_code=201)


@mcp.custom_route("/cells/mcp/files/{file_uuid}", methods=["GET"])
async def download_stream(request):
    """Stream a stored file to a browser/curl using a short-lived signed token."""
    file_uuid = request.path_params.get("file_uuid", "")
    token = request.query_params.get("token", "")
    try:
        core.files.verify_download_token(token, expected_uuid=file_uuid)
    except (ValueError, RuntimeError) as exc:
        return JSONResponse({"error": "forbidden", "detail": str(exc)}, status_code=403)
    try:
        handle = core.storage.resolve(file_uuid)
    except ValueError as exc:
        return JSONResponse({"error": "not found", "detail": str(exc)}, status_code=404)
    try:
        temp_path = core.files.download_to_temp(handle)
    except Exception as exc:
        return JSONResponse({"error": "download failed", "detail": str(exc)}, status_code=502)
    # This route bypasses ToolMetricsMiddleware, so it must account for the
    # bytes itself; otherwise the daily byte quota can be sidestepped by using
    # the signed streaming link instead of the download_file tool.
    try:
        size = os.path.getsize(temp_path)
    except OSError:
        size = 0
    decision = core.auth.consume_bytes(core.auth.current_identity(), size)
    if not decision.allowed:
        _remove_quietly(temp_path)
        core.observability.record_rejection("quota_exceeded")
        return JSONResponse(
            {"error": "quota_exceeded",
             "detail": "Daily byte quota exhausted; retry after midnight UTC."},
            status_code=429, headers={"retry-after": str(decision.retry_after)})
    return FileResponse(
        temp_path,
        media_type=core.files.media_type_for(handle),
        filename=core.files.download_filename(handle),
        background=BackgroundTask(_remove_quietly, temp_path),
    )

# --- browser client page ----------------------------------------------------
# core/web/mcp_client.html served from THIS server, so it shares the MCP
# endpoint's origin. That is the whole point: a page loaded from any other
# origin is blocked by CORS (this server sends no CORS headers, deliberately),
# while a same-origin page is not subject to the check at all — a browser only
# enforces CORS across origins. No CORS configuration is needed for this route.
# The page lives inside the ``core.web`` package so it ships in the wheel as
# package data; a loose scripts/ asset would be missing from pip installs.
_CLIENT_PAGE = Path(__file__).resolve().parent / 'core' / 'web' / 'mcp_client.html'

# The page declares the endpoint it should default to as
#   <meta name="mcp-path" content="__MCP_PATH__">
# and this route substitutes the deployment's real path, because MCP_PATH is
# configurable (/mcp in the images, /cells/mcp in the shipped manifests). Opened
# straight from disk instead of through this route, the placeholder is left
# untouched and the page falls back to its own built-in default endpoint.
_MCP_PATH_META_RE = re.compile(r'(<meta\s+name="mcp-path"\s+content=")[^"]*(")')


def _default_http_path() -> str:
    """The path this deployment serves the streamable-http MCP endpoint on."""
    return os.getenv('MCP_PATH') or '/mcp'


@mcp.custom_route("/cells/mcp/client", methods=["GET"])
async def client_page(request):
    """Serve the browser client page, same-origin with the MCP endpoint."""
    try:
        html = _CLIENT_PAGE.read_text(encoding='utf-8')
    except OSError as exc:
        # The page is package data of core.web, so this only happens when the
        # install is incomplete (e.g. an sdist build filtered *.html out). Report
        # that plainly instead of returning an empty 200 that looks like a
        # broken page.
        return JSONResponse(
            {"error": "client page unavailable",
             "detail": f"{_CLIENT_PAGE} could not be read: {exc}",
             "hint": "core/web/mcp_client.html must be installed with the package"},
            status_code=404)
    # Escape defensively before injecting into an HTML attribute: the value
    # comes from the environment.
    safe_path = _default_http_path().replace('&', '&amp;').replace('"', '&quot;').replace('<', '&lt;')
    html, substitutions = _MCP_PATH_META_RE.subn(lambda m: m.group(1) + safe_path + m.group(2), html, count=1)
    if not substitutions:
        logging.getLogger('mcp').warning(
            'client page %s has no mcp-path meta tag; serving it unmodified so it '
            'falls back to its built-in default endpoint', _CLIENT_PAGE)
    return HTMLResponse(html)

# Register at import time so any embedding that imports this module (a test
# client, `fastmcp run mcp_server.py:mcp`, or an ASGI host) sees the full tool
# list without having to call run_server(). The guard inside register_tools()
# keeps this idempotent with run_server()'s own call.
register_tools()

if __name__ == '__main__':
    run_server()