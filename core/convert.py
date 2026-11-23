"""
<copyright company="Aspose" file="core/convert.py">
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
import json
import os
import re
from pathlib import Path
from asposecellscloud.models import SaveOptionsData
from asposecellscloud.requests import (
    ConvertSpreadsheetRequest,
    ConvertSpreadsheetToCsvRequest,
    ConvertSpreadsheetToJsonRequest,
    ConvertSpreadsheetToPdfRequest,
    SaveSpreadsheetAsRequest,
)

from core import storage
from core.formats import apply_fit_mode, get_save_options_with_save_format
from core.io import max_output_bytes
from core.utils.cloud import call_cloud
from core.utils.spreadsheet_util import decode_base64_payload, get_cells_cloud_client

# Aspose save formats are short alphanumeric names (``pdf``, ``xlsx``, ``html``).
# Validating here keeps an empty/multi-segment value out of Path.with_suffix
# (which raises a raw ValueError) and out of the cloud request.
_FORMAT_RE = re.compile(r"^[A-Za-z][A-Za-z0-9]{0,15}$")


def _validated_format(target_format: str) -> str:
    """Return a stripped, well-formed format name or raise ``ValueError``."""
    fmt = (target_format or "").strip()
    if not fmt:
        raise ValueError("target_format is required (for example 'pdf', 'csv', 'json', 'xlsx').")
    if not _FORMAT_RE.fullmatch(fmt):
        raise ValueError(
            f"Invalid target_format {target_format!r}: use a format name such as 'pdf' or 'xlsx'.")
    return fmt


def _read_and_remove(temp_file_path: str) -> str:
    """Read a temporary file returned by the SDK, delete it, return Base64 text."""
    try:
        limit = max_output_bytes()
        # Refuse before reading: the cap exists to protect process memory, so it
        # must not require buffering the whole (possibly huge) artifact first.
        size = os.path.getsize(temp_file_path)
        if limit and size > limit:
            raise ValueError(
                f"Converted output is {size} bytes, which exceeds "
                f"MCP_MAX_OUTPUT_BYTES={limit}. Configure a larger limit or save "
                "the result with save_spreadsheet_as and use get_download_link.")
        with open(temp_file_path, "rb") as file:
            file_bytes = file.read()
        return base64.b64encode(file_bytes).decode('utf-8')
    finally:
        if os.path.exists(temp_file_path):
            os.remove(temp_file_path)


def _save_as(file_uuid: str, target_format: str, save_options_data: SaveOptionsData) -> str:
    """Run one cloud save-as and register the produced file in the registry.

    The output uuid is :func:`storage.allocate`d first so its cloud path can be
    told to the API via ``save_options_data.filename``; the reservation is
    committed only when the cloud reports success and aborted (never left
    dangling) on failure. The source workbook is resolved through the registry so
    its real cloud folder/name drive the request.
    """
    target_format = _validated_format(target_format)
    source = storage.resolve(file_uuid)
    # The output is named after the source with the target extension, so a
    # downloaded artifact keeps a meaningful name (book1.pdf rather than File).
    # original_name is None for an upload made without file_name, so fall back to
    # the handle's cloud object name (the default "File") — that value is always
    # present, keeping the output name well-defined for unnamed uploads too.
    original_name = source.get("original_name")
    new_name = str(Path(original_name or source["name"]).with_suffix(f".{target_format}"))
    output_uuid = storage.allocate(original_name=original_name, source="converted", name=new_name)
    # The /saveas endpoint is given a root-relative storage path ("<out_uuid>/<name>")
    # so the output lands where download_file resolves it. This is covered by the
    # live Docker test (tests/test_cells_cloud_mcp_docker.py::
    # test_upload_save_download_workflow), which saves as and then downloads the
    # result; the registry path layout is derived in core/storage.path_for.
    save_options_data.filename = storage.path_for(output_uuid, new_name)
    request = SaveSpreadsheetAsRequest(
        source["name"], target_format,
        save_options_data=save_options_data, folder=source["folder"])
    try:
        response = call_cloud(get_cells_cloud_client().save_spreadsheet_as, request)
    except Exception:
        storage.abort(output_uuid)
        raise
    if "OK" == response.status:
        storage.commit(output_uuid)
        return storage.public_id(output_uuid)
    storage.abort(output_uuid)
    # Surface a failed cloud save as an error instead of a silent None, so an
    # agent never receives a bare "None" file_uuid for a write that did not happen.
    raise RuntimeError(
        f"Save-as to {target_format!r} failed with cloud status: {response.status!r}")


def save_spreadsheet_as(file_uuid: str, target_format: str) -> str:
    save_options_data = SaveOptionsData()
    return _save_as(file_uuid, target_format, save_options_data)


def save_spreadsheet_as_with_scaling_mode(file_uuid: str, target_format: str, scaling_mode: str) -> str:
    target_format = _validated_format(target_format)
    save_options_data = SaveOptionsData()
    mode = (scaling_mode or "").strip()
    if mode and mode.lower() != "noscaling":
        save_options = get_save_options_with_save_format(target_format)
        if save_options is None:
            raise ValueError(
                f"scaling_mode cannot be applied: no typed save options exist for target format {target_format!r}."
            )
        apply_fit_mode(save_options, mode)  # raises ValueError for unsupported modes/formats
        save_options_data.save_options = save_options
    return _save_as(file_uuid, target_format, save_options_data)


def save_spreadsheet_as_with_save_options_json_data(file_uuid: str, target_format: str, save_options_json_data: str) -> str:
    target_format = _validated_format(target_format)
    save_options_data = SaveOptionsData()
    if save_options_json_data:
        save_options = get_save_options_with_save_format(target_format)
        if save_options is None:
            # Silently dropping the caller's options would produce an output that
            # looks successful but ignores every requested setting. Fail loudly,
            # matching apply_fit_mode and _apply_json_save_options.
            raise ValueError(
                f"save_options_json_data cannot be applied: no typed save options "
                f"exist for target format {target_format!r}.")
        _apply_json_save_options(save_options, save_options_json_data)
        save_options_data.save_options = save_options
    return _save_as(file_uuid, target_format, save_options_data)


def _declared_fields(save_options) -> set[str]:
    """Attribute names a save-options model declares (its own + inherited fields).

    The Aspose SDK models carry an ``attribute_map`` (snake_case attribute ->
    public/PascalCase API name) on every class in the hierarchy, so the declared
    set is the union across the MRO. Models without such metadata return an empty
    set (the caller then falls back to ``hasattr``).
    """
    declared = set()
    for klass in type(save_options).__mro__:
        attribute_map = getattr(klass, "attribute_map", None)
        if isinstance(attribute_map, dict):
            declared.update(attribute_map)
    return declared


def _apply_json_save_options(save_options, save_options_json_data: str) -> None:
    """Apply user-provided JSON options onto a typed save-options model in place.

    Keys may be the model's snake_case attribute names (``display_doc_title``) or
    its public/PascalCase API field names (``DisplayDocTitle``); both route to the
    same attribute. Keys the selected options model does not declare raise a
    ``ValueError`` instead of being silently dropped, and malformed or non-object
    JSON is rejected with a clear message — matching the fail-loud policy used for
    scaling modes (see core.formats.apply_fit_mode).
    """
    if not save_options_json_data:
        return
    try:
        data = json.loads(save_options_json_data)
    except json.JSONDecodeError as exc:
        raise ValueError(f"save_options_json_data is not valid JSON: {exc}") from exc
    if not isinstance(data, dict):
        raise ValueError("save_options_json_data must be a JSON object of option names and values.")

    declared = _declared_fields(save_options)
    # Reverse the attribute_map so PascalCase API names resolve to attributes too.
    api_name_to_field = {
        api_name: field
        for klass in type(save_options).__mro__
        for field, api_name in (getattr(klass, "attribute_map", None) or {}).items()
    }

    resolved = {}
    for key, value in data.items():
        field = key if (not declared or key in declared) else api_name_to_field.get(key)
        if not declared:
            # No field metadata: fall back to touching existing attributes only.
            if not hasattr(save_options, field):
                raise ValueError(f"Unknown save option {key!r} for {type(save_options).__name__}.")
        if field is None:
            raise ValueError(
                f"Unknown save option {key!r} for {type(save_options).__name__}. "
                f"Supported options: {sorted(declared)}."
            )
        resolved[field] = value

    for field, value in resolved.items():
        setattr(save_options, field, value)


def convert_spreadsheet_to_pdf(spreadsheet_b64string: str) -> str:
    request = ConvertSpreadsheetToPdfRequest(
        decode_base64_payload(spreadsheet_b64string, "spreadsheet_b64string"))
    temp_file_path = call_cloud(get_cells_cloud_client().convert_spreadsheet_to_pdf, request)
    return _read_and_remove(temp_file_path)


def convert_excel_to_csv(spreadsheet_b64string: str) -> str:
    request = ConvertSpreadsheetToCsvRequest(
        decode_base64_payload(spreadsheet_b64string, "spreadsheet_b64string"))
    temp_file_path = call_cloud(get_cells_cloud_client().convert_spreadsheet_to_csv, request)
    return _read_and_remove(temp_file_path)


def convert_spreadsheet_to_json(spreadsheet_b64string: str) -> str:
    request = ConvertSpreadsheetToJsonRequest(
        decode_base64_payload(spreadsheet_b64string, "spreadsheet_b64string"))
    temp_file_path = call_cloud(get_cells_cloud_client().convert_spreadsheet_to_json, request)
    return _read_and_remove(temp_file_path)


def convert_spreadsheet(spreadsheet_b64string: str, format: str) -> str:
    format = _validated_format(format)
    request = ConvertSpreadsheetRequest(
        decode_base64_payload(spreadsheet_b64string, "spreadsheet_b64string"), format=format)
    temp_file_path = call_cloud(get_cells_cloud_client().convert_spreadsheet, request)
    return _read_and_remove(temp_file_path)


# Curated "format + page setup" combinations for the common export requests.
# Each preset is validated the same way an explicit target_format/scaling_mode
# pair is (core.formats.apply_fit_mode), so a preset can never silently ignore
# its page setting. Add presets sparingly: they are a convenience layer over the
# existing save-as tools, not a second format registry.
CONVERSION_PRESETS: dict[str, dict] = {
    "pdf": {"format": "PDF", "description": "PDF with the workbook's own page setup."},
    "pdf-one-page": {
        "format": "PDF", "scaling_mode": "FitSheetOnOnePage",
        "description": "PDF that fits each worksheet on one page."},
    "xps": {"format": "XPS", "description": "XPS with the workbook's own page setup."},
    "xps-one-page": {
        "format": "XPS", "scaling_mode": "FitSheetOnOnePage",
        "description": "XPS that fits each worksheet on one page."},
    "xps-fit-columns": {
        "format": "XPS", "scaling_mode": "FitAllColumnsOnOnePage",
        "description": "XPS with all columns of each worksheet on one page."},
    "csv": {"format": "CSV", "description": "Comma-separated values (first worksheet)."},
    "json": {"format": "JSON", "description": "JSON data export."},
    "html": {"format": "HTML", "description": "HTML web page."},
    "xlsx": {"format": "XLSX", "description": "Modern Excel workbook (Office Open XML)."},
    "ods": {"format": "ODS", "description": "OpenDocument spreadsheet."},
    "markdown": {"format": "MARKDOWN", "description": "Markdown document."},
    "png": {"format": "PNG", "description": "PNG image of the worksheet."},
}


def list_conversion_presets() -> dict:
    """Every preset name with the format/page setup it applies."""
    return {
        "count": len(CONVERSION_PRESETS),
        "presets": [
            {
                "name": name,
                "format": entry["format"],
                "scaling_mode": entry.get("scaling_mode"),
                "description": entry["description"],
            }
            for name, entry in CONVERSION_PRESETS.items()
        ],
    }


def resolve_conversion_preset(preset: str) -> dict:
    """Look up a preset by name (case-insensitive) or raise ``ValueError``."""
    key = (preset or "").strip().lower()
    entry = CONVERSION_PRESETS.get(key)
    if entry is None:
        raise ValueError(
            f"Unknown conversion preset {preset!r}. Available presets: "
            f"{', '.join(sorted(CONVERSION_PRESETS))}.")
    return entry


def convert_with_preset(file_uuid: str, preset: str) -> str:
    """Save a stored workbook using a named preset; returns the new file_uuid."""
    entry = resolve_conversion_preset(preset)
    scaling_mode = entry.get("scaling_mode")
    if scaling_mode:
        return save_spreadsheet_as_with_scaling_mode(
            file_uuid, entry["format"], scaling_mode)
    return save_spreadsheet_as(file_uuid, entry["format"])


def convert_b64(spreadsheet_b64string: str, target_format: str) -> str:
    """Convert inline Base64 content, choosing the dedicated endpoint when one exists.

    This is the single entry point behind the MCP ``convert`` tool, replacing the
    six near-identical per-format tools. PDF/CSV/JSON keep using the dedicated
    SDK endpoints the old tools used; every other format goes through the generic
    ``convert_spreadsheet`` endpoint.
    """
    target = _validated_format(target_format)
    normalized = target.lower()
    if normalized == "pdf":
        return convert_spreadsheet_to_pdf(spreadsheet_b64string)
    if normalized == "csv":
        return convert_excel_to_csv(spreadsheet_b64string)
    if normalized == "json":
        return convert_spreadsheet_to_json(spreadsheet_b64string)
    return convert_spreadsheet(spreadsheet_b64string, target)
