"""
<copyright company="Aspose" file="core/edit.py">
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

import json
import os
import threading
import time
from collections import OrderedDict

from asposecellscloud.requests import (
    AddTextInRemoteSpreadsheetRequest,
    ConvertTextInRemoteSpreadsheetRequest,
    GetStructureInRemoteSpreadsheetRequest,
    RemoveCharactersByPositionInRemoteSpreadsheetRequest,
    RemoveCharactersInRemoteSpreadsheetRequest,
    TrimCharacterInRemoteSpreadsheetRequest,
    UpdateWordCaseInRemoteSpreadsheetRequest,
)

from core import storage
from core.utils.cloud import call_cloud
from core.utils.spreadsheet_util import get_cells_cloud_client, resolve_worksheet_range


def _client():
    return get_cells_cloud_client()


# Parsed workbook structures are cached per file uuid: every text tool needs the
# sheet list only to validate the worksheet name and resolve a default range,
# yet a structure read returns the whole workbook and costs a cloud round trip.
# Edits never rename sheets or shrink/move the used range, so a short TTL is
# safe; a uuid's structure also changes identity on save-as (new uuid). The LRU
# is bounded so a long-lived server cannot accumulate whole-workbook JSON.
_STRUCTURE_CACHE_SIZE_ENV = "MCP_STRUCTURE_CACHE_SIZE"
_STRUCTURE_CACHE_TTL_ENV = "MCP_STRUCTURE_CACHE_TTL_SECONDS"
_DEFAULT_STRUCTURE_CACHE_SIZE = 4
_DEFAULT_STRUCTURE_CACHE_TTL = 300.0

_STRUCTURE_CACHE: "OrderedDict[str, tuple[float, dict]]" = OrderedDict()
_STRUCTURE_CACHE_LOCK = threading.Lock()


def _structure_cache_size() -> int:
    """Maximum cached structures (``MCP_STRUCTURE_CACHE_SIZE``, default 4).

    ``0`` (or a non-positive/unparseable-to-non-positive value) disables the
    cache; unparseable values fall back to the default.
    """
    raw = os.getenv(_STRUCTURE_CACHE_SIZE_ENV)
    if raw is None or not str(raw).strip():
        return _DEFAULT_STRUCTURE_CACHE_SIZE
    try:
        return int(float(raw))
    except ValueError:
        return _DEFAULT_STRUCTURE_CACHE_SIZE


def _structure_cache_ttl() -> float:
    """Seconds a cached structure stays valid (``MCP_STRUCTURE_CACHE_TTL_SECONDS``)."""
    raw = os.getenv(_STRUCTURE_CACHE_TTL_ENV)
    if raw is None or not str(raw).strip():
        return _DEFAULT_STRUCTURE_CACHE_TTL
    try:
        return float(raw)
    except ValueError:
        return _DEFAULT_STRUCTURE_CACHE_TTL


def reset_structure_cache() -> None:
    """Drop every cached structure (tests, or after an out-of-band workbook change)."""
    with _STRUCTURE_CACHE_LOCK:
        _STRUCTURE_CACHE.clear()


def _workbook_structure(client, handle) -> dict:
    """Parsed structure for ``handle``, read at most once per TTL/size window."""
    size = _structure_cache_size()
    ttl = _structure_cache_ttl()
    enabled = size > 0 and ttl > 0
    key = handle["uuid"]
    now = time.monotonic()
    if enabled:
        with _STRUCTURE_CACHE_LOCK:
            cached = _STRUCTURE_CACHE.get(key)
            if cached is not None:
                if now - cached[0] < ttl:
                    _STRUCTURE_CACHE.move_to_end(key)
                    return cached[1]
                del _STRUCTURE_CACHE[key]  # stale entry
    raw = call_cloud(
        client.get_structure_in_remote_spreadsheet,
        GetStructureInRemoteSpreadsheetRequest(handle["name"], folder=handle["folder"]))
    structure = json.loads(raw)
    if enabled:
        with _STRUCTURE_CACHE_LOCK:
            _STRUCTURE_CACHE[key] = (now, structure)
            _STRUCTURE_CACHE.move_to_end(key)
            while len(_STRUCTURE_CACHE) > size:
                _STRUCTURE_CACHE.popitem(last=False)
    return structure


def workbook_structure(file_uuid: str) -> dict:
    """Parsed structure of a stored workbook (shared cached read).

    Resolves ``file_uuid`` through the registry first, so unknown/expired ids
    fail with the documented ``ValueError`` before any cloud call. The result is
    the parsed structure JSON described in :mod:`core.management`; read-only
    tools (range reads, worksheet summaries) reuse the same short-TTL cache as
    the editing tools instead of paying for another whole-workbook read.
    """
    handle = storage.resolve(file_uuid)
    return _workbook_structure(_client(), handle)


def _execute(file_uuid, worksheet, _range, method, build_request) -> bool:
    """Resolve the target sheet/range once, then run a single mutation request.

    The file uuid is resolved through the registry first (raising a clear error
    for unknown/expired uuids) and the real cloud folder/name then drive both the
    structure read and the mutation. Worksheet/range semantics stay consistent
    (see ``resolve_worksheet_range``) and each call performs one structure read
    plus one edit instead of one edit per worksheet.

    A cloud response other than ``OK`` raises :class:`RuntimeError` carrying that
    status instead of returning ``False``: the caller (usually an agent) would
    otherwise have no way to tell a rejected edit from a successful one, and the
    save-as tools already fail loudly for the same reason.
    """
    handle = storage.resolve(file_uuid)
    client = _client()
    structure = _workbook_structure(client, handle)
    sheet_name, resolved_range = resolve_worksheet_range(structure, worksheet, _range)
    request = build_request(sheet_name, resolved_range, handle)
    # Mutation: retry explicit 429/5xx rejections, never a lost connection.
    response = call_cloud(getattr(client, method), request, retry_connection=False)
    status = response.status
    if status != "OK":
        raise RuntimeError(f"{method} failed with cloud status: {status!r}")
    return True


def trim_text(file_uuid, worksheet=None, _range=None, trim_text=' ') -> bool:
    def build(sheet, rng, handle):
        if trim_text == ' ':
            return TrimCharacterInRemoteSpreadsheetRequest(
                handle["name"], sheet, rng, trim_leading=True, trim_trailing=True, folder=handle["folder"])
        return TrimCharacterInRemoteSpreadsheetRequest(
            handle["name"], sheet, rng, trim_content=trim_text, trim_leading=True, trim_trailing=True, folder=handle["folder"])
    return _execute(file_uuid, worksheet, _range, "trim_character_in_remote_spreadsheet", build)


def trim_text_from_leading(file_uuid, worksheet=None, _range=None, trim_text=' ') -> bool:
    def build(sheet, rng, handle):
        if trim_text == ' ':
            return TrimCharacterInRemoteSpreadsheetRequest(
                handle["name"], sheet, rng, trim_leading=True, folder=handle["folder"])
        return TrimCharacterInRemoteSpreadsheetRequest(
            handle["name"], sheet, rng, trim_content=trim_text, trim_leading=True, folder=handle["folder"])
    return _execute(file_uuid, worksheet, _range, "trim_character_in_remote_spreadsheet", build)


def trim_text_from_trailing(file_uuid, worksheet=None, _range=None, trim_text=' ') -> bool:
    def build(sheet, rng, handle):
        if trim_text == ' ':
            return TrimCharacterInRemoteSpreadsheetRequest(
                handle["name"], sheet, rng, trim_trailing=True, folder=handle["folder"])
        return TrimCharacterInRemoteSpreadsheetRequest(
            handle["name"], sheet, rng, trim_content=trim_text, trim_trailing=True, folder=handle["folder"])
    return _execute(file_uuid, worksheet, _range, "trim_character_in_remote_spreadsheet", build)


def remove_extra_line_breaks(file_uuid, worksheet=None, _range=None) -> bool:
    def build(sheet, rng, handle):
        return TrimCharacterInRemoteSpreadsheetRequest(
            handle["name"], sheet, rng, remove_extra_line_breaks=True, folder=handle["folder"])
    return _execute(file_uuid, worksheet, _range, "trim_character_in_remote_spreadsheet", build)


def remove_all_line_breaks(file_uuid, worksheet=None, _range=None) -> bool:
    def build(sheet, rng, handle):
        return TrimCharacterInRemoteSpreadsheetRequest(
            handle["name"], sheet, rng, remove_all_line_breaks=True, folder=handle["folder"])
    return _execute(file_uuid, worksheet, _range, "trim_character_in_remote_spreadsheet", build)


def word_case(file_uuid, worksheet=None, _range=None, word_case_type='UpperCase') -> bool:
    def build(sheet, rng, handle):
        return UpdateWordCaseInRemoteSpreadsheetRequest(
            handle["name"], sheet, rng, word_case_type, folder=handle["folder"])
    return _execute(file_uuid, worksheet, _range, "update_word_case_in_remote_spreadsheet", build)


def _remove_character_set(file_uuid, worksheet, _range, character_sets) -> bool:
    def build(sheet, rng, handle):
        return RemoveCharactersInRemoteSpreadsheetRequest(
            handle["name"], sheet, rng, remove_text_method="RemoveCharacterSets",
            character_sets=character_sets, folder=handle["folder"])
    return _execute(file_uuid, worksheet, _range, "remove_characters_in_remote_spreadsheet", build)


def remove_non_printing_characters(file_uuid, worksheet=None, _range=None) -> bool:
    return _remove_character_set(file_uuid, worksheet, _range, "NonPrintingCharacters")


def remove_text_characters(file_uuid, worksheet=None, _range=None) -> bool:
    return _remove_character_set(file_uuid, worksheet, _range, "TextCharacters")


def remove_numeric_characters(file_uuid, worksheet=None, _range=None) -> bool:
    return _remove_character_set(file_uuid, worksheet, _range, "NumericCharacters")


def remove_symbols(file_uuid, worksheet=None, _range=None) -> bool:
    return _remove_character_set(file_uuid, worksheet, _range, "Symbols")


def remove_punctuation_marks(file_uuid, worksheet=None, _range=None) -> bool:
    return _remove_character_set(file_uuid, worksheet, _range, "PunctuationMarks")


def remove_custom_characters(file_uuid, worksheet=None, _range=None, custom_characters='', case_sensitive=False) -> bool:
    def build(sheet, rng, handle):
        return RemoveCharactersInRemoteSpreadsheetRequest(
            handle["name"], sheet, rng, remove_text_method="RemoveCustomCharacter",
            remove_custom_value=custom_characters, case_sensitive=case_sensitive, folder=handle["folder"])
    return _execute(file_uuid, worksheet, _range, "remove_characters_in_remote_spreadsheet", build)


def remove_first_n_characters(file_uuid, worksheet=None, _range=None, number=0) -> bool:
    def build(sheet, rng, handle):
        return RemoveCharactersByPositionInRemoteSpreadsheetRequest(
            handle["name"], sheet, rng, the_first_n_characters=number, folder=handle["folder"])
    return _execute(file_uuid, worksheet, _range, "remove_characters_in_remote_spreadsheet", build)


def remove_last_n_characters(file_uuid, worksheet=None, _range=None, number=0) -> bool:
    def build(sheet, rng, handle):
        return RemoveCharactersByPositionInRemoteSpreadsheetRequest(
            handle["name"], sheet, rng, the_last_n_characters=number, folder=handle["folder"])
    return _execute(file_uuid, worksheet, _range, "remove_characters_in_remote_spreadsheet", build)


def remove_before_text(file_uuid, worksheet=None, _range=None, text='', case_sensitive=False) -> bool:
    def build(sheet, rng, handle):
        return RemoveCharactersByPositionInRemoteSpreadsheetRequest(
            handle["name"], sheet, rng, all_characters_before_text=text,
            case_sensitive=case_sensitive, folder=handle["folder"])
    return _execute(file_uuid, worksheet, _range, "remove_characters_in_remote_spreadsheet", build)


def remove_after_text(file_uuid, worksheet=None, _range=None, text='', case_sensitive=False) -> bool:
    def build(sheet, rng, handle):
        return RemoveCharactersByPositionInRemoteSpreadsheetRequest(
            handle["name"], sheet, rng, all_characters_after_text=text,
            case_sensitive=case_sensitive, folder=handle["folder"])
    return _execute(file_uuid, worksheet, _range, "remove_characters_in_remote_spreadsheet", build)


def add_text_at_head(file_uuid, worksheet=None, _range=None, text='') -> bool:
    def build(sheet, rng, handle):
        return AddTextInRemoteSpreadsheetRequest(handle["name"], sheet, rng, text, "AtTheBeginning", folder=handle["folder"])
    return _execute(file_uuid, worksheet, _range, "add_text_in_remote_spreadsheet", build)


def add_text_at_tail(file_uuid, worksheet=None, _range=None, text='') -> bool:
    def build(sheet, rng, handle):
        return AddTextInRemoteSpreadsheetRequest(handle["name"], sheet, rng, text, "AtTheEnd", folder=handle["folder"])
    return _execute(file_uuid, worksheet, _range, "add_text_in_remote_spreadsheet", build)


def add_text_before_text(file_uuid, worksheet=None, _range=None, text='', select_text='') -> bool:
    def build(sheet, rng, handle):
        return AddTextInRemoteSpreadsheetRequest(
            handle["name"], sheet, rng, text, "BeforeText", select_text=select_text, folder=handle["folder"])
    return _execute(file_uuid, worksheet, _range, "add_text_in_remote_spreadsheet", build)


def add_text_after_text(file_uuid, worksheet=None, _range=None, text='', select_text='') -> bool:
    def build(sheet, rng, handle):
        return AddTextInRemoteSpreadsheetRequest(
            handle["name"], sheet, rng, text, "AfterText", select_text=select_text, folder=handle["folder"])
    return _execute(file_uuid, worksheet, _range, "add_text_in_remote_spreadsheet", build)


def convert_number_to_text(file_uuid, worksheet=None, _range=None) -> bool:
    def build(sheet, rng, handle):
        return ConvertTextInRemoteSpreadsheetRequest(
            handle["name"], sheet, rng, convert_text_type="ConvertNumberToText", folder=handle["folder"])
    return _execute(file_uuid, worksheet, _range, "convert_text_in_remote_spreadsheet", build)


def convert_line_break_to_text(file_uuid, worksheet=None, _range=None, target_text='') -> bool:
    def build(sheet, rng, handle):
        return ConvertTextInRemoteSpreadsheetRequest(
            handle["name"], sheet, rng, convert_text_type="ConvertLinebreak",
            target_characters=target_text, folder=handle["folder"])
    return _execute(file_uuid, worksheet, _range, "convert_text_in_remote_spreadsheet", build)


# --- unified text-editing entry point ---------------------------------------
# The MCP surface exposes ONE ``edit_text`` tool instead of 22 near-identical
# tools. Each tool used to repeat the same worksheet/range paragraph and burn
# that text in every client's context window. The operations below are the same
# implementations, dispatched by name; the legacy tool names are accepted as
# operation aliases so an existing call needs only a mechanical translation.

EDIT_OPERATIONS = (
    "trim",
    "trim_leading",
    "trim_trailing",
    "remove_extra_line_breaks",
    "remove_all_line_breaks",
    "word_case",
    "remove_non_printing_characters",
    "remove_text_characters",
    "remove_numeric_characters",
    "remove_symbols",
    "remove_punctuation_marks",
    "remove_custom_characters",
    "remove_first_n_characters",
    "remove_last_n_characters",
    "remove_before_text",
    "remove_after_text",
    "add_text_at_head",
    "add_text_at_tail",
    "add_text_before_text",
    "add_text_after_text",
    "convert_number_to_text",
    "convert_line_break_to_text",
)

# Names of the pre-consolidation tools. Keeping them as operations means the
# migration is "move the name into operation=", not "learn a new vocabulary".
_EDIT_ALIASES = {
    "trim_text": "trim",
    "trim_text_from_leading": "trim_leading",
    "trim_text_from_trailing": "trim_trailing",
}

_WORD_CASE_TYPES = ("UpperCase", "LowerCase", "TitleCase", "SentenceCase", "ToggleCase")


def canonical_operation(operation: str) -> str:
    """Map a legacy tool name to its canonical operation, validating unknowns."""
    name = (operation or "").strip()
    name = _EDIT_ALIASES.get(name, name)
    if name not in EDIT_OPERATIONS:
        raise ValueError(
            f"Unknown operation {operation!r}. Valid operations: "
            + ", ".join(EDIT_OPERATIONS))
    return name


def _resolve_target_range(cell_range, legacy_range):
    """Accept ``range`` and the deprecated ``_range``; reject conflicting values."""
    if cell_range not in (None, "") and legacy_range not in (None, "") and cell_range != legacy_range:
        raise ValueError(
            "Pass either 'range' or the deprecated '_range', not both with "
            "different values.")
    return cell_range if cell_range not in (None, "") else legacy_range


def _required(value, name):
    """Return a required string argument, failing before any cloud call."""
    if value is None or str(value) == "":
        raise ValueError(f"operation requires a non-empty '{name}' argument.")
    return str(value)


def edit_text(file_uuid, operation, worksheet=None, range=None, _range=None,
              text=None, select_text=None, target_text=None,
              custom_characters=None, number=None, case_sensitive=False,
              word_case_type='UpperCase', trim_characters=' ') -> bool:
    """Run one text-editing operation on a stored workbook.

    This is the single dispatch point behind the ``edit_text`` MCP tool. It
    keeps the per-operation validation in one place and raises ``ValueError``
    with the missing argument's name instead of sending an incomplete request
    to the cloud. ``range`` is the documented spelling; ``_range`` is accepted
    for clients written against the old per-operation tools.
    """
    op = canonical_operation(operation)
    target = _resolve_target_range(range, _range)

    if op == 'trim':
        return trim_text(file_uuid, worksheet, target, trim_characters)
    if op == 'trim_leading':
        return trim_text_from_leading(file_uuid, worksheet, target, trim_characters)
    if op == 'trim_trailing':
        return trim_text_from_trailing(file_uuid, worksheet, target, trim_characters)
    if op == 'remove_extra_line_breaks':
        return remove_extra_line_breaks(file_uuid, worksheet, target)
    if op == 'remove_all_line_breaks':
        return remove_all_line_breaks(file_uuid, worksheet, target)
    if op == 'word_case':
        if word_case_type not in _WORD_CASE_TYPES:
            raise ValueError(
                f"word_case_type must be one of {', '.join(_WORD_CASE_TYPES)}, "
                f"got {word_case_type!r}.")
        return word_case(file_uuid, worksheet, target, word_case_type)
    if op == 'remove_non_printing_characters':
        return remove_non_printing_characters(file_uuid, worksheet, target)
    if op == 'remove_text_characters':
        return remove_text_characters(file_uuid, worksheet, target)
    if op == 'remove_numeric_characters':
        return remove_numeric_characters(file_uuid, worksheet, target)
    if op == 'remove_symbols':
        return remove_symbols(file_uuid, worksheet, target)
    if op == 'remove_punctuation_marks':
        return remove_punctuation_marks(file_uuid, worksheet, target)
    if op == 'remove_custom_characters':
        return remove_custom_characters(
            file_uuid, worksheet, target,
            _required(custom_characters, 'custom_characters'), bool(case_sensitive))
    if op in ('remove_first_n_characters', 'remove_last_n_characters'):
        if number is None or isinstance(number, bool) or int(number) < 1:
            raise ValueError(
                f"operation {op!r} requires 'number' to be an integer >= 1.")
        function = remove_first_n_characters if op == 'remove_first_n_characters' else remove_last_n_characters
        return function(file_uuid, worksheet, target, int(number))
    if op in ('remove_before_text', 'remove_after_text'):
        delimiter = _required(text, 'text')
        function = remove_before_text if op == 'remove_before_text' else remove_after_text
        return function(file_uuid, worksheet, target, delimiter, bool(case_sensitive))
    if op in ('add_text_at_head', 'add_text_at_tail'):
        addition = _required(text, 'text')
        function = add_text_at_head if op == 'add_text_at_head' else add_text_at_tail
        return function(file_uuid, worksheet, target, addition)
    if op in ('add_text_before_text', 'add_text_after_text'):
        addition = _required(text, 'text')
        selector = _required(select_text, 'select_text')
        function = add_text_before_text if op == 'add_text_before_text' else add_text_after_text
        return function(file_uuid, worksheet, target, addition, selector)
    if op == 'convert_number_to_text':
        return convert_number_to_text(file_uuid, worksheet, target)
    # convert_line_break_to_text: an empty replacement is valid (delete breaks).
    if target_text is None:
        raise ValueError("operation 'convert_line_break_to_text' requires a 'target_text' argument.")
    return convert_line_break_to_text(file_uuid, worksheet, target, target_text)
