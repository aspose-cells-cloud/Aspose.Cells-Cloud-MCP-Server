"""
<copyright company="Aspose" file="core/read.py">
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

Read-only workbook inspection: cell-range reads and worksheet summaries.

Both tools operate on a stored workbook (``file_uuid``) and reuse the parsed
workbook structure that :mod:`core.edit` already caches for its short TTL, so
choosing a worksheet or resolving the default used range does not trigger an
extra whole-workbook round trip per call.

A range read returns the *values* of a range as a sparse list of cells plus a
small dense grid. Empty cells are omitted from the sparse list (the API only
returns populated cells) and appear as ``None`` in the grid. Size caps keep a
single read from flooding the caller's context window or the server's memory:
an oversized range fails with a clear "narrow the range" error instead of
silently truncating data.
"""

from __future__ import annotations

from asposecellscloud.requests import GetWorksheetCellsRangeValueRequest

from core import storage
from core.edit import workbook_structure
from core.utils.cloud import call_cloud
from core.utils.spreadsheet_util import (
    get_cells_cloud_client,
    num_to_cell,
    resolve_worksheet_range,
)

# Hard caps for one range read. The sparse list is the authoritative result;
# the dense grid is only built while it stays small (a used range can be wide
# but nearly empty, where a grid would waste many times the real data size).
_MAX_RANGE_CELLS = 50_000
_MAX_GRID_CELLS = 20_000

# Collections in the structure JSON that make up a useful worksheet summary.
# Both the PascalCase keys the structure endpoint documents and the camelCase
# variants seen in some responses are accepted.
_SUMMARY_COLLECTIONS = {
    "tables": ("Tables", "tables"),
    "charts": ("Charts", "charts"),
    "pivot_tables": ("PivotTables", "pivotTables"),
    "shapes": ("Shapes", "shapes"),
    "pictures": ("Pictures", "pictures"),
    "merged_cells": ("MergedCells", "mergedCells"),
    "hyperlinks": ("Hyperlinks", "hyperlinks"),
    "comments": ("Comments", "comments"),
    "validations": ("Validations", "validations"),
    "conditional_formattings": ("ConditionalFormattings", "conditionalFormattings"),
}


def _field(obj, *names, default=None):
    """Read the first present field from an SDK model or a plain dict.

    The SDK normally deserializes responses into model instances, but result
    payloads can also arrive as dicts (or models whose attribute names differ
    in case). Accepting both keeps the reader independent of that detail.
    """
    if obj is None:
        return default
    if isinstance(obj, dict):
        for name in names:
            if name in obj:
                return obj[name]
        folded = {str(key).replace("_", "").lower(): value for key, value in obj.items()}
        for name in names:
            key = name.replace("_", "").lower()
            if key in folded:
                return folded[key]
        return default
    for name in names:
        if hasattr(obj, name):
            return getattr(obj, name)
    return default


def _scalar(value):
    """Turn an SDK enum/scalar into something JSON-serializable."""
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    inner = getattr(value, "value", None)
    if isinstance(inner, (str, int, float, bool)):
        return inner
    return str(value)


def _cell_entry(cell) -> dict:
    """One sparse cell result (0-based row/column, value, formula, type)."""
    return {
        "row": _field(cell, "row_index", "rowIndex"),
        "column": _field(cell, "column_index", "columnIndex"),
        "value": _scalar(_field(cell, "value")),
        "formula": _scalar(_field(cell, "formula")),
        "type": _scalar(_field(cell, "type")),
    }


def _response_cells(response) -> list:
    """The cell list carried by a ``RangeValueResponse`` (empty when absent)."""
    cells = _field(response, "cells_list", "cellsList", "CellsList")
    if not cells:
        return []
    return list(cells)


def _dense_grid(cells: list[dict]) -> dict | None:
    """Row-major grid of values relative to the top-left cell, when small enough."""
    rows = [c["row"] for c in cells if isinstance(c["row"], int)]
    columns = [c["column"] for c in cells if isinstance(c["column"], int)]
    if not rows or not columns:
        return None
    first_row, first_column = min(rows), min(columns)
    height = max(rows) - first_row + 1
    width = max(columns) - first_column + 1
    if height <= 0 or width <= 0 or height * width > _MAX_GRID_CELLS:
        return None
    grid = [[None] * width for _ in range(height)]
    for cell in cells:
        row, column = cell["row"], cell["column"]
        if isinstance(row, int) and isinstance(column, int):
            grid[row - first_row][column - first_column] = cell["value"]
    return {"first_row": first_row, "first_column": first_column, "rows": grid}


def read_range(file_uuid: str, worksheet: str | None = None,
               range: str | None = None) -> dict:
    """Read a cell range from a stored workbook.

    ``worksheet`` defaults to the first worksheet and ``range`` to that sheet's
    used range (``A1:<last data cell>``), matching the editing tools. Cell
    coordinates are 0-based; Excel-style formulas are included when the cell has
    one. Ranges larger than :data:`_MAX_RANGE_CELLS` are rejected rather than
    truncated.
    """
    handle = storage.resolve(file_uuid)
    structure = workbook_structure(file_uuid)
    sheet_name, resolved_range = resolve_worksheet_range(
        structure, worksheet, (range or "").strip() or None)

    request = GetWorksheetCellsRangeValueRequest(
        handle["name"], sheet_name, namerange=resolved_range,
        folder=handle["folder"])
    response = call_cloud(get_cells_cloud_client().get_worksheet_cells_range_value, request)
    raw_cells = _response_cells(response)
    if len(raw_cells) > _MAX_RANGE_CELLS:
        raise ValueError(
            f"Range {resolved_range!r} contains {len(raw_cells)} populated cells, "
            f"which exceeds the {_MAX_RANGE_CELLS}-cell read limit. Narrow the "
            "range or read it worksheet by worksheet.")
    cells = [_cell_entry(cell) for cell in raw_cells]
    result = {
        "file_uuid": storage.public_id(handle),
        "worksheet": sheet_name,
        "range": resolved_range,
        "cell_count": len(cells),
        "cells": cells,
    }
    grid = _dense_grid(cells)
    if grid is not None:
        result["grid"] = grid
    return result


def _collection_count(worksheet: dict, names: tuple[str, ...]) -> int:
    for name in names:
        value = worksheet.get(name)
        if isinstance(value, (list, tuple)):
            return len(value)
    return 0


def summarize_workbook(file_uuid: str) -> dict:
    """Worksheet names, used ranges and nested-object counts for a stored file.

    This is the compact alternative to returning the full structure JSON: it is
    meant to answer "which sheets and how big are they?" before a range read or
    an edit. Deep object details (column formulas, shape coordinates) remain in
    ``get_structure_with_file_uuid``.
    """
    handle = storage.resolve(file_uuid)
    structure = workbook_structure(file_uuid)
    worksheets = (structure or {}).get("Worksheets") or []
    summaries = []
    for index, worksheet in enumerate(worksheets):
        if not isinstance(worksheet, dict):
            continue
        max_row = worksheet.get("MaxDataRow")
        max_column = worksheet.get("MaxDataColumn")
        has_data = (isinstance(max_row, int) and isinstance(max_column, int)
                    and max_row >= 0 and max_column >= 0)
        entry = {
            "name": worksheet.get("Name"),
            "index": worksheet.get("Index", index),
            "used_range": f"A1:{num_to_cell(max_row, max_column)}" if has_data else "A1",
            "row_count": max_row + 1 if has_data else 0,
            "column_count": max_column + 1 if has_data else 0,
        }
        for key, names in _SUMMARY_COLLECTIONS.items():
            entry[key] = _collection_count(worksheet, names)
        summaries.append(entry)
    return {
        "file_uuid": storage.public_id(handle),
        "name": handle.get("original_name") or handle.get("name"),
        "worksheet_count": len(summaries),
        "worksheets": summaries,
    }
