"""
<copyright company="Aspose" file="core/storage.py">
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

SQLite-backed file-handle registry for Aspose Cloud Storage files.

A file's **uuid is its unique id** — the value handed to MCP callers and passed
back on later calls. Different users may upload files with the same real name;
the uuid is what guarantees uniqueness, never the file name. The cloud location
is a *pure function* of the uuid and the stored object name:

- one cloud file per uuid, at ``<uuid>/<name>`` (``folder=<uuid>``). The object
  ``name`` is the upload's own file name when one is supplied, else the default
  ``File`` — so an upload of ``report.xlsx`` lives at ``<uuid>/report.xlsx`` and
  an unnamed upload at ``<uuid>/File``. This mirrors the ``folder`` + ``name``
  arguments used by the Aspose Cells Cloud "remote spreadsheet" APIs; because the
  folder is the unique uuid, no two uploads ever collide even when they share a
  name.

The file is created by targeting the *uuid folder itself* with the upload
request (:func:`upload_folder`): the Cells storage upload endpoint treats its
``path`` argument as the destination **folder** and names the object after the
uploaded part, so uploading to the folder with the part named ``<name>`` is what
makes ``<uuid>/<name>`` exist. Every consumer (download, edits, save-as source)
then addresses the file at that ``<folder>/<name>`` — which is why the upload
must *not* be pointed at :func:`path_for` itself (that would store the object one
folder deeper than consumers look for it).

The folder is always the uuid (derivable), so the only location piece the
registry must remember is the object ``name`` (the upload's file name, or the
default ``File``) — together with the other metadata that cannot be derived from
the uuid (original human file name, provenance, timestamps, two-phase conversion
state and an optional TTL). All of it lives in SQLite, so the registry stays tiny
and offers transaction-safe writes, cheap existence checks and GC bookkeeping
without scanning the cloud.

This server is unauthenticated today (directly usable); when Aspose Cloud
authentication is integrated later, per-account scoping can be layered on top
without touching the uuid/layout model.

The database file lives under ``MCP_STATE_DIR`` (or the platform user-data
directory) and should sit on a writable volume in containers.

The registry is internal: no MCP tools are exposed here. Callers use
:func:`create` / :func:`allocate` when producing a file and :func:`resolve` /
:func:`path_for` when consuming one.
"""

import os
import sqlite3
import threading
import time
import uuid as _uuid
from pathlib import Path

# Storage layout (see module docstring): folder == uuid; object name is the
# upload's file_name when provided, else this default.
INNER_FILE_NAME = "File"

# Row ``status`` values.
_STATUS_READY = "ready"
_STATUS_ALLOCATED = "allocated"


def _default_db_path() -> Path:
    state_dir = os.getenv("MCP_STATE_DIR")
    if state_dir:
        return Path(state_dir) / "registry.db"
    # platformdirs is a declared dependency; import lazily so importing this
    # module never requires it (hermetic tests always init with a temp path).
    from platformdirs import user_data_dir

    return Path(user_data_dir("aspose-cells-cloud-mcp")) / "registry.db"


_DB_PATH: Path | None = None


def _db_path() -> Path:
    if _DB_PATH is None:
        return _default_db_path()
    return _DB_PATH


_SCHEMA = """
CREATE TABLE IF NOT EXISTS file_handles (
    uuid          TEXT PRIMARY KEY,
    original_name TEXT,
    name          TEXT NOT NULL DEFAULT 'File',  -- cloud object name under folder=uuid
    source        TEXT NOT NULL DEFAULT 'uploaded',
    status        TEXT NOT NULL DEFAULT 'ready',  -- 'allocated' | 'ready'
    created_at    INTEGER NOT NULL,
    last_used_at  INTEGER NOT NULL,
    expires_at    INTEGER,
    size_bytes    INTEGER
);
"""

_INDEXES = """
CREATE INDEX IF NOT EXISTS idx_file_handles_expires ON file_handles(expires_at);
CREATE INDEX IF NOT EXISTS idx_file_handles_name ON file_handles(original_name);
"""


def init(db_path=None) -> Path:
    """Point the registry at ``db_path`` (default: env/platform dir) and create it.

    Safe to call repeatedly; returns the resolved database path. Databases from
    earlier designs (a ``folder``/``name`` mapping table and/or a ``token``
    primary key) are rebuilt losslessly onto the ``uuid``-keyed metadata schema.
    """
    global _DB_PATH
    path = Path(db_path) if db_path else _default_db_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    _DB_PATH = path
    with sqlite3.connect(path) as conn:
        conn.executescript(_SCHEMA)
        _migrate_legacy(conn)       # pre-uuid (token/folder/name) schema, if present
        _migrate_name_column(conn)  # uuid schema without the object `name` column
        _migrate_size_column(conn)  # uuid schema without the size_bytes column
        conn.executescript(_INDEXES)
    return path


def _migrate_legacy(conn: sqlite3.Connection) -> None:
    """Rebuild a pre-``uuid`` table into the uuid-keyed, metadata-first schema.

    Old designs stored the primary key in a ``token`` column and duplicated
    ``folder``/``name``. ``token`` maps to ``uuid`` and ``folder`` (always equal)
    is derived, but the real cloud object ``name`` is carried over losslessly so
    existing handles keep pointing at their file.
    """
    columns = [row[1] for row in conn.execute("PRAGMA table_info(file_handles)")]
    if "uuid" in columns:
        return
    has_name = "name" in columns
    select_name = "name" if has_name else repr(INNER_FILE_NAME)
    conn.executescript(
        f"""
        ALTER TABLE file_handles RENAME TO file_handles_legacy;
        CREATE TABLE file_handles (
            uuid          TEXT PRIMARY KEY,
            original_name TEXT,
            name          TEXT NOT NULL DEFAULT 'File',
            source        TEXT NOT NULL DEFAULT 'uploaded',
            status        TEXT NOT NULL DEFAULT 'ready',
            created_at    INTEGER NOT NULL,
            last_used_at  INTEGER NOT NULL,
            expires_at    INTEGER
        );
        INSERT INTO file_handles
            (uuid, original_name, name, source, status, created_at, last_used_at, expires_at)
        SELECT token, original_name, {select_name}, source, status,
               created_at, last_used_at, expires_at
            FROM file_handles_legacy;
        DROP TABLE file_handles_legacy;
        """
    )


def _migrate_name_column(conn: sqlite3.Connection) -> None:
    """Add the cloud object ``name`` column to a uuid-keyed schema that lacks it.

    Older ``uuid``-schema databases stored only ``original_name`` (metadata) and
    derived the object name as the constant ``File``. Such rows' real cloud
    objects are named ``File``, so backfill with that default.
    """
    columns = [row[1] for row in conn.execute("PRAGMA table_info(file_handles)")]
    if "name" in columns:
        return
    conn.execute(
        f"ALTER TABLE file_handles ADD COLUMN name TEXT NOT NULL DEFAULT '{INNER_FILE_NAME}'"
    )


def _migrate_size_column(conn: sqlite3.Connection) -> None:
    """Add ``size_bytes`` to databases created before cost accounting existed.

    Uploads record their decoded size; conversions may leave it NULL because
    the cloud output size is not known without an extra round trip. The value
    only feeds diagnostics/quotas, never path resolution.
    """
    columns = [row[1] for row in conn.execute("PRAGMA table_info(file_handles)")]
    if "size_bytes" in columns:
        return
    conn.execute("ALTER TABLE file_handles ADD COLUMN size_bytes INTEGER")


def _connect() -> sqlite3.Connection:
    if _DB_PATH is None:
        init()  # lazy first-use: create the default DB so callers need no setup
    conn = sqlite3.connect(str(_db_path()), timeout=10)
    conn.row_factory = sqlite3.Row
    return conn


def _now() -> int:
    return int(time.time())


def _default_ttl_seconds(ttl_seconds: int | None) -> int | None:
    """Effective TTL: explicit argument wins, otherwise ``MCP_FILE_TTL_HOURS`` env."""
    if ttl_seconds is not None:
        return ttl_seconds
    raw = os.getenv("MCP_FILE_TTL_HOURS")
    if raw:
        try:
            return int(float(raw) * 3600)
        except ValueError:
            return None
    return None


def _expires_at(ttl_seconds: int | None, now: int) -> int | None:
    ttl = _default_ttl_seconds(ttl_seconds)
    return now + ttl if ttl else None


def _handle(row) -> dict:
    """Row dict plus the derived cloud-location fields every caller relies on."""
    handle = dict(row)
    handle["folder"] = handle["uuid"]          # derived, never stored
    handle["name"] = row["name"] or INNER_FILE_NAME  # stored cloud object name
    handle.setdefault("size_bytes", None)
    return handle


def _decode_signed(value) -> dict | None:
    """Decode a signed handle id, or return ``None`` for a bare uuid.

    Three dot-separated parts is the signed-handle format; a bare uuid contains
    no dots, so the two cannot be confused. Imported lazily to keep this module
    importable without the signing configuration.
    """
    if not isinstance(value, str) or value.count(".") != 2:
        return None
    from core import handles
    return handles.decode(value)


def _uuid_of(value) -> str:
    """The registry uuid carried by a bare uuid or a signed handle."""
    signed = _decode_signed(value)
    return signed["uuid"] if signed is not None else value


def public_id(handle_or_uuid) -> str:
    """The id to hand back to callers: signed when enabled, else the bare uuid.

    Accepts a resolved handle dict (preferred, so no database read is needed) or
    a bare uuid. When signing is disabled this is the identity function, which
    keeps every existing caller and test working.
    """
    from core import handles
    if not handles.enabled():
        return handle_or_uuid["uuid"] if isinstance(handle_or_uuid, dict) else handle_or_uuid
    handle = handle_or_uuid if isinstance(handle_or_uuid, dict) else get(handle_or_uuid)
    if handle is None:
        raise ValueError(f"Unknown file uuid: {handle_or_uuid}")
    return handles.encode(handle)


def object_name(file_name: str | None) -> str:
    """Cloud object name to store a file under, derived from a human file name.

    Reduces ``file_name`` to a single, safe storage-path segment and falls back
    to the default (``File``) when it is absent, empty or unusable — matching
    the ``name`` a resolved handle reports, so the upload key and every later
    lookup always agree. Converted outputs pass ``None`` and get the default.
    """
    if not file_name or not file_name.strip():
        return INNER_FILE_NAME
    cleaned = file_name.strip()
    # keep only the final path segment on both separator conventions
    for sep in ("/", "\\"):
        cleaned = cleaned.rpartition(sep)[2]
    cleaned = cleaned.strip()
    if not cleaned or cleaned in (".", ".."):
        return INNER_FILE_NAME
    return cleaned


# Best-effort GC throttle: expired handles are purged opportunistically on file
# insertion (the main source of registry growth) so long-lived servers do not
# accumulate dead rows. Deleting the orphaned *cloud* files is a separate
# best-effort concern; this only keeps the registry bounded.
_GC_INTERVAL_SECONDS = 60.0
_last_gc_monotonic = 0.0
_GC_LOCK = threading.Lock()

# Optional callback invoked for each expired handle before its row is deleted.
# core.files installs one that deletes the cloud object too, so opportunistic
# registry GC no longer leaves paid-for files orphaned in cloud storage. The
# callback is best-effort: a failure must not keep the row forever.
_EXPIRED_HANDLER = None


def set_expired_handler(handler) -> None:
    """Install (or clear with ``None``) the cloud-cleanup callback for GC."""
    global _EXPIRED_HANDLER
    _EXPIRED_HANDLER = handler


def _maybe_purge_expired() -> None:
    """Purge expired handles at most once per ``_GC_INTERVAL_SECONDS`` (best effort).

    Deleting the local rows is a cheap SQL statement and stays synchronous;
    the optional cloud cleanup is dispatched to a daemon thread so a slow (or
    retrying) ``delete_file`` call can never delay a file registration. A
    process that exits before that thread finishes merely leaves the cloud
    objects for the next GC, which is the same best-effort contract as before.
    """
    global _last_gc_monotonic
    now_mono = time.monotonic()
    with _GC_LOCK:
        if now_mono - _last_gc_monotonic < _GC_INTERVAL_SECONDS:
            return
        _last_gc_monotonic = now_mono
    try:
        handles = _delete_expired_rows(_now())
    except Exception:
        return  # GC is best-effort; never fail a file registration because of it
    handler = _EXPIRED_HANDLER
    if handles and handler is not None:
        threading.Thread(
            target=_cleanup_handles,
            args=(handler, handles),
            name="mcp-registry-gc",
            daemon=True,
        ).start()


def _cleanup_handles(handler, handles: list[dict]) -> None:
    """Run the captured cloud-cleanup callback off the request thread."""
    for handle in handles:
        try:
            handler(handle)
        except Exception:
            pass  # best effort: the local rows are already gone


def _insert(uuid: str, original_name, name: str, source: str, status: str,
            ttl_seconds: int | None, now: int, size_bytes: int | None = None) -> None:
    _maybe_purge_expired()
    expires = _expires_at(ttl_seconds, now)
    with _connect() as conn:
        conn.execute(
            "INSERT INTO file_handles "
            "(uuid, original_name, name, source, status, created_at, last_used_at, expires_at, size_bytes) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (uuid, original_name, name, source, status, now, now, expires, size_bytes),
        )


def create(original_name: str | None = None, source: str = "uploaded",
           ttl_seconds: int | None = None, uuid: str | None = None,
           name: str | None = None, size_bytes: int | None = None) -> str:
    """Register a new upload and return its file uuid.

    ``name`` is the cloud object name the file is (or will be) stored under in
    the ``<uuid>`` folder; it defaults to :func:`object_name` of
    ``original_name`` — i.e. an upload named ``report.xlsx`` is stored at
    ``<uuid>/report.xlsx``, an unnamed one at ``<uuid>/File``. The row is created
    ``ready``; the caller then writes the bytes to :func:`upload_folder`'s
    location. ``uuid`` is only overridable for tests. ``size_bytes`` is the
    decoded payload size, recorded for diagnostics and byte quotas.
    """
    name = name or object_name(original_name)
    uuid = uuid or _uuid.uuid4().hex
    _insert(uuid, original_name, name, source, _STATUS_READY, ttl_seconds, _now(), size_bytes)
    return uuid


def allocate(original_name: str | None = None, source: str = "converted", name: str | None = None,
             ttl_seconds: int | None = None, size_bytes: int | None = None) -> str:
    """Reserve a file uuid for an output file that does not exist in cloud yet.

    ``name`` is the cloud object name the output will be stored under; when it is
    omitted it falls back to :func:`object_name` of ``original_name`` — i.e. the
    default ``File``, matching :func:`create`. Callers that know the output's
    human name (save-as derives ``book1.pdf`` from its source) pass it so the
    downloaded artifact keeps a meaningful name. The row is created with
    ``status='allocated'`` so :func:`resolve` refuses it until the cloud write
    succeeds; call :func:`commit` on success or :func:`abort` to discard the
    reservation.
    """
    uuid = _uuid.uuid4().hex
    # `name` is NOT NULL in the schema, so it must never be inserted as NULL:
    # object_name() supplies the default for callers that pass neither.
    _insert(uuid, original_name, name or object_name(original_name), source,
            _STATUS_ALLOCATED, ttl_seconds, _now(), size_bytes)
    return uuid


def commit(uuid: str) -> None:
    """Mark an allocated file uuid as usable (cloud write succeeded)."""
    with _connect() as conn:
        cur = conn.execute(
            "UPDATE file_handles SET status = ? WHERE uuid = ?",
            (_STATUS_READY, uuid),
        )
    if cur.rowcount == 0:
        raise ValueError(f"Unknown file uuid: {uuid}")


def abort(uuid: str) -> None:
    """Discard a file-uuid reservation (cloud write failed / not performed)."""
    with _connect() as conn:
        conn.execute("DELETE FROM file_handles WHERE uuid = ?", (uuid,))


def resolve(file_id: str) -> dict:
    """Return the handle dict for a usable file id, else raise ``ValueError``.

    ``file_id`` may be a bare registry uuid or a signed handle (see
    :mod:`core.handles`). A signed handle that has no row on this replica is
    still valid: the signature proves the uuid/name/expiry, so a deployment can
    run without a shared registry. When the row does exist, the registry remains
    authoritative (status, expiry, refreshed ``last_used_at``).

    Raises with a clear message when the id is unknown, not yet committed
    (``allocated``), expired or tampered with. The returned dict carries the
    derived ``folder``/``name`` cloud-location fields.

    Validity and the touch are one atomic ``UPDATE``: a separate
    ``SELECT``-then-``UPDATE`` could lose the row to a concurrent
    :func:`purge_expired` (GC runs from another request thread), turning the
    re-read into ``None`` and raising a confusing ``TypeError`` instead of the
    documented ``ValueError``.
    """
    signed = _decode_signed(file_id)
    uuid = signed["uuid"] if signed is not None else file_id
    now = _now()
    with _connect() as conn:
        cur = conn.execute(
            "UPDATE file_handles SET last_used_at = ? "
            "WHERE uuid = ? AND status = ? AND (expires_at IS NULL OR expires_at > ?)",
            (now, uuid, _STATUS_READY, now),
        )
        if cur.rowcount == 0:
            # Re-read only to explain *why* nothing matched; do not touch again.
            row = conn.execute(
                "SELECT * FROM file_handles WHERE uuid = ?", (uuid,)
            ).fetchone()
            if row is None:
                if signed is not None:
                    if signed["expires_at"] is not None and signed["expires_at"] <= now:
                        raise ValueError(f"Unknown or expired file id: {file_id}")
                    # Stateless replica: the signature vouches for this handle.
                    return signed
                raise ValueError(f"Unknown or expired file uuid: {uuid}")
            if row["expires_at"] is not None and row["expires_at"] <= now:
                raise ValueError(f"Unknown or expired file id: {file_id}")
            raise ValueError(f"File id {file_id} is not ready yet.")
        # The row was matched and touched in the same statement, so it cannot
        # have been purged in between; re-read for the refreshed last_used_at.
        row = conn.execute(
            "SELECT * FROM file_handles WHERE uuid = ?", (uuid,)
        ).fetchone()
        if row is None:  # pragma: no cover - defensive; row was just updated
            raise ValueError(f"Unknown or expired file id: {file_id}")
        return _handle(row)


def get(file_id: str) -> dict | None:
    """Return a handle without validating or touching it (``None`` if unknown).

    Used by file-management tools that must be able to report or delete an
    expired row; :func:`resolve` remains the gate for using a file. A signed
    handle with no local row is returned from its payload, so delete/info work
    on any replica. Raises ``ValueError`` for a tampered signed handle.
    """
    signed = _decode_signed(file_id)
    uuid = signed["uuid"] if signed is not None else file_id
    with _connect() as conn:
        row = conn.execute("SELECT * FROM file_handles WHERE uuid = ?", (uuid,)).fetchone()
    if row is not None:
        return _handle(row)
    return signed


def set_size(file_id: str, size_bytes: int | None) -> None:
    """Record the decoded byte size of a stored file (best effort)."""
    if size_bytes is None or size_bytes < 0:
        return
    try:
        uuid = _uuid_of(file_id)
    except ValueError:
        return  # never let a malformed id fail a successful download
    with _connect() as conn:
        conn.execute("UPDATE file_handles SET size_bytes = ? WHERE uuid = ?",
                     (int(size_bytes), uuid))


def upload_folder(uuid: str) -> str:
    """Destination to give the Cells **upload** request for a file uuid.

    The upload endpoint takes a destination *folder* and creates the object at
    ``<folder>/<part name>`` (see the module docstring), so this is just the
    uuid. Use this for :class:`asposecellscloud.UploadFileRequest`, sending the
    bytes as a part named after the file's :func:`object_name`; consumers then
    address the uploaded file with :func:`path_for` using the handle's ``name``.
    Passing :func:`path_for` here instead would store the object one level too
    deep.
    """
    return uuid


def path_for(uuid: str, name: str | None = None) -> str:
    """Storage path (``<folder>/<name>``) for a file uuid.

    ``name`` defaults to the constant ``File``; callers resolving a real handle
    should pass the handle's ``name`` so named uploads (``<uuid>/report.xlsx``)
    are addressed correctly. The path is a pure function of the uuid + name, so
    no database read is needed; :func:`resolve` is the place to validate that a
    uuid actually exists.
    """
    return f"{uuid}/{name or INNER_FILE_NAME}"


def remove(file_id: str) -> dict | None:
    """Delete the handle row and return it (so the caller can also delete the
    cloud file). Returns ``None`` when the uuid was unknown.

    A signed handle whose row lives on another replica returns its payload, so
    the caller can still delete the cloud object.
    """
    signed = _decode_signed(file_id)
    uuid = signed["uuid"] if signed is not None else file_id
    with _connect() as conn:
        row = conn.execute(
            "SELECT * FROM file_handles WHERE uuid = ?", (uuid,)
        ).fetchone()
        conn.execute("DELETE FROM file_handles WHERE uuid = ?", (uuid,))
    if row is not None:
        return _handle(row)
    return signed


def find_expired(now: int | None = None) -> list[dict]:
    """Expired handles without deleting them (dry-run support for cleanup)."""
    now = now or _now()
    with _connect() as conn:
        rows = conn.execute(
            "SELECT * FROM file_handles WHERE expires_at IS NOT NULL AND expires_at <= ? "
            "ORDER BY created_at",
            (now,),
        ).fetchall()
    return [_handle(r) for r in rows]


def _delete_expired_rows(now: int) -> list[dict]:
    """Atomically remove and return expired handle rows (no cloud calls)."""
    with _connect() as conn:
        rows = conn.execute(
            "SELECT * FROM file_handles WHERE expires_at IS NOT NULL AND expires_at <= ?",
            (now,),
        ).fetchall()
        handles = [_handle(r) for r in rows]
        if rows:
            conn.execute(
                "DELETE FROM file_handles WHERE expires_at IS NOT NULL AND expires_at <= ?",
                (now,),
            )
    return handles


def purge_expired(now: int | None = None) -> list[dict]:
    """Delete expired handles and return them.

    Each handle is offered to the optional cloud-cleanup handler first, so the
    paid-for cloud object is removed whenever an SDK client is available. The
    handler is best-effort; the local row is deleted either way to keep the
    registry bounded. Explicit callers (cleanup tools/tests) get the synchronous
    form; opportunistic GC uses :func:`_maybe_purge_expired`, which deletes the
    local rows synchronously and runs this handler off the request thread.
    """
    handles = _delete_expired_rows(now or _now())
    handler = _EXPIRED_HANDLER
    if handler is not None:
        _cleanup_handles(handler, handles)
    return handles


def count() -> int:
    with _connect() as conn:
        return conn.execute("SELECT COUNT(*) FROM file_handles").fetchone()[0]


def list_files(limit: int | None = None, offset: int = 0) -> list[dict]:
    """Ready handles, newest first, optionally paged."""
    sql = ("SELECT * FROM file_handles WHERE status = ? "
           "ORDER BY created_at DESC, uuid")
    params: list = [_STATUS_READY]
    if limit is not None:
        sql += " LIMIT ? OFFSET ?"
        params.extend([max(0, int(limit)), max(0, int(offset))])
    with _connect() as conn:
        rows = conn.execute(sql, params).fetchall()
    return [_handle(r) for r in rows]
