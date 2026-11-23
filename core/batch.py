"""
<copyright company="Aspose" file="core/batch.py">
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

Bounded background batch jobs for multi-file and multi-step work.

Some requests are naturally a list: export ten workbooks, summarize every
sheet of a few files, read several ranges. Running those one tool call at a
time blocks the agent for a long time and burns a call/quota slot per item.
``submit_batch`` accepts a list of operations, returns a ``batch_id``
immediately, and runs the operations on a small worker pool; ``get_batch``
reports progress and results.

State is deliberately **in-process**: this server already keeps its registry
in SQLite and runs one replica, so a shared job store would add infrastructure
for no gain. Jobs therefore die with the process; callers must treat results as
short-lived (``MCP_BATCH_TTL_SECONDS``). Every operation still goes through the
same ``core.convert`` / ``core.read`` code paths as the direct tools, so file
handles, output caps and cloud retry semantics are unchanged.

Safety properties:

- a batch is capped (``MCP_BATCH_MAX_OPERATIONS``) and so is the number of
  retained jobs, so a caller cannot grow memory without bound;
- results are size-capped (``_MAX_RESULT_BYTES``): a range read that would
  produce a huge payload fails that item with a clear message instead of
  pinning megabytes in the job store;
- the operation list is validated before the job is created, so an unknown
  operation or a missing file uuid is reported synchronously.
"""

from __future__ import annotations

import copy
import json
import os
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor

from core import convert, read

_MAX_OPERATIONS_ENV = "MCP_BATCH_MAX_OPERATIONS"
_MAX_JOBS_ENV = "MCP_BATCH_MAX_JOBS"
_WORKERS_ENV = "MCP_BATCH_WORKERS"
_TTL_ENV = "MCP_BATCH_TTL_SECONDS"

_DEFAULT_MAX_OPERATIONS = 20
_DEFAULT_MAX_JOBS = 50
_DEFAULT_WORKERS = 2
_DEFAULT_TTL = 3600

# A result is returned inline from get_batch on every poll. Above this size the
# item fails and the caller is told to run the operation directly instead.
_MAX_RESULT_BYTES = 2 * 1024 * 1024

_STATUS_QUEUED = "queued"
_STATUS_RUNNING = "running"
_STATUS_COMPLETED = "completed"
_STATUS_FAILED = "failed"
_FINISHED = frozenset({_STATUS_COMPLETED, _STATUS_FAILED})

_LOCK = threading.Lock()
_JOBS: dict[str, dict] = {}
_EXECUTOR: ThreadPoolExecutor | None = None


def _int_env(name: str, default: int, minimum: int, maximum: int) -> int:
    raw = os.getenv(name)
    if raw is None or not str(raw).strip():
        return default
    try:
        value = int(float(raw))
    except ValueError:
        return default
    return value if minimum <= value <= maximum else default


def max_operations() -> int:
    """Maximum operations accepted in one batch (1-200)."""
    return _int_env(_MAX_OPERATIONS_ENV, _DEFAULT_MAX_OPERATIONS, 1, 200)


def max_jobs() -> int:
    """Maximum retained jobs (1-1000); finished jobs are evicted first."""
    return _int_env(_MAX_JOBS_ENV, _DEFAULT_MAX_JOBS, 1, 1000)


def workers() -> int:
    """Background worker threads (1-8)."""
    return _int_env(_WORKERS_ENV, _DEFAULT_WORKERS, 1, 8)


def ttl_seconds() -> int:
    """How long a finished job stays queryable (60 s - 24 h)."""
    return _int_env(_TTL_ENV, _DEFAULT_TTL, 60, 86400)


def _executor() -> ThreadPoolExecutor:
    global _EXECUTOR
    with _LOCK:
        if _EXECUTOR is None:
            _EXECUTOR = ThreadPoolExecutor(max_workers=workers(),
                                           thread_name_prefix="mcp-batch")
        return _EXECUTOR


def _require_text(value, field: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"Batch operation field {field!r} must be a non-empty string.")
    return value.strip()


def _normalize_operation(entry: dict, index: int) -> dict:
    """Validate one operation and keep only the arguments the runner needs."""
    operation = _require_text(entry.get("operation"), "operation")
    file_uuid = _require_text(entry.get("file_uuid"), "file_uuid")
    normalized = {"operation": operation, "file_uuid": file_uuid}

    if operation == "convert":
        preset = entry.get("preset")
        target_format = entry.get("target_format")
        if isinstance(preset, str) and preset.strip():
            convert.resolve_conversion_preset(preset)  # fail fast on a typo
            normalized["preset"] = preset.strip()
        elif isinstance(target_format, str) and target_format.strip():
            normalized["target_format"] = target_format.strip()
        else:
            raise ValueError(
                f"Batch operation {index} ('convert') needs 'preset' or 'target_format'.")
    elif operation == "read_range":
        for field in ("worksheet", "range"):
            value = entry.get(field)
            if value is not None:
                normalized[field] = _require_text(value, field)
    elif operation != "summary":
        raise ValueError(
            f"Batch operation {index} has unknown operation {operation!r}. "
            "Supported operations: convert, read_range, summary.")
    return normalized


def _normalize_operations(operations) -> list[dict]:
    if not isinstance(operations, list):
        raise ValueError("operations must be a list of operation objects.")
    if not operations:
        raise ValueError("operations must contain at least one operation.")
    limit = max_operations()
    if len(operations) > limit:
        raise ValueError(
            f"Batch accepts at most {limit} operations; got {len(operations)}.")
    normalized = []
    for index, entry in enumerate(operations):
        if not isinstance(entry, dict):
            raise ValueError(f"Batch operation {index} must be an object.")
        normalized.append(_normalize_operation(entry, index))
    return normalized


def _run_operation(operation: dict):
    """Execute one validated operation through the direct-tool code path."""
    file_uuid = operation["file_uuid"]
    kind = operation["operation"]
    if kind == "convert":
        if operation.get("preset"):
            return convert.convert_with_preset(file_uuid, operation["preset"])
        return convert.save_spreadsheet_as(file_uuid, operation["target_format"])
    if kind == "read_range":
        return read.read_range(file_uuid, operation.get("worksheet"), operation.get("range"))
    return read.summarize_workbook(file_uuid)


def _result_is_too_large(result) -> bool:
    try:
        encoded = json.dumps(result, default=str).encode("utf-8")
    except (TypeError, ValueError):
        return False
    return len(encoded) > _MAX_RESULT_BYTES


def _set_status(job: dict, status: str, **fields) -> None:
    with _LOCK:
        job["status"] = status
        job.update(fields)


def _run_job(job: dict) -> None:
    _set_status(job, _STATUS_RUNNING, started_at=int(time.time()))
    try:
        for item in job["operations"]:
            with _LOCK:
                item["status"] = _STATUS_RUNNING
            try:
                result = _run_operation(item["_args"])
                if _result_is_too_large(result):
                    raise ValueError(
                        f"Operation {item['index']} produced a result larger than "
                        f"{_MAX_RESULT_BYTES} bytes; run it directly instead.")
            except Exception as exc:  # report per-item failure, keep the batch going
                with _LOCK:
                    item["status"] = _STATUS_FAILED
                    item["error"] = f"{type(exc).__name__}: {exc}"
                    job["failed"] += 1
            else:
                with _LOCK:
                    item["status"] = _STATUS_COMPLETED
                    item["result"] = result
                    job["completed"] += 1
        _set_status(job, _STATUS_COMPLETED, finished_at=int(time.time()))
    except BaseException as exc:  # defensive: never leave a job "running" forever
        with _LOCK:
            job["error"] = f"{type(exc).__name__}: {exc}"
        _set_status(job, _STATUS_FAILED, finished_at=int(time.time()))
    finally:
        job["_done"].set()


def _prune_jobs(now: int) -> None:
    """Drop expired finished jobs, then oldest finished ones to stay under cap."""
    with _LOCK:
        cutoff = now - ttl_seconds()
        for batch_id, job in list(_JOBS.items()):
            if job["finished_at"] is not None and job["finished_at"] < cutoff:
                del _JOBS[batch_id]
        limit = max_jobs()
        while len(_JOBS) >= limit:
            finished = [(job["finished_at"] or 0, batch_id)
                        for batch_id, job in _JOBS.items()
                        if job["status"] in _FINISHED]
            if not finished:
                raise ValueError(
                    f"Batch limit reached ({limit} jobs); wait for a running batch "
                    "to finish or retrieve and retry later.")
            del _JOBS[min(finished)[1]]


def _public(job: dict) -> dict:
    """Job view safe to return (private keys and raw arguments removed)."""
    with _LOCK:
        return {
            "batch_id": job["batch_id"],
            "status": job["status"],
            "submitted_at": job["submitted_at"],
            "started_at": job["started_at"],
            "finished_at": job["finished_at"],
            "total": job["total"],
            "completed": job["completed"],
            "failed": job["failed"],
            "error": job.get("error"),
            "operations": [
                {key: copy.deepcopy(value) for key, value in item.items()
                 if not key.startswith("_")}
                for item in job["operations"]
            ],
        }


def submit_batch(operations) -> dict:
    """Validate ``operations``, queue them, and return the job summary."""
    normalized = _normalize_operations(operations)
    now = int(time.time())
    _prune_jobs(now)
    batch_id = uuid.uuid4().hex
    job = {
        "batch_id": batch_id,
        "status": _STATUS_QUEUED,
        "submitted_at": now,
        "started_at": None,
        "finished_at": None,
        "total": len(normalized),
        "completed": 0,
        "failed": 0,
        "error": None,
        "operations": [
            {"index": index, "operation": entry["operation"],
             "status": "pending", "result": None, "error": None,
             "_args": entry}
            for index, entry in enumerate(normalized)
        ],
        "_done": threading.Event(),
    }
    with _LOCK:
        _JOBS[batch_id] = job
    try:
        _executor().submit(_run_job, job)
    except BaseException:
        with _LOCK:
            _JOBS.pop(batch_id, None)
        raise
    return {
        "batch_id": batch_id,
        "status": _STATUS_QUEUED,
        "total": job["total"],
        "hint": "Poll get_batch with this batch_id for progress and results.",
    }


def get_batch(batch_id: str) -> dict:
    """Progress and per-operation results for one batch."""
    if not isinstance(batch_id, str) or not batch_id.strip():
        raise ValueError("batch_id must be a non-empty string.")
    with _LOCK:
        job = _JOBS.get(batch_id.strip())
    if job is None:
        raise ValueError(f"Unknown or expired batch id: {batch_id}")
    return _public(job)


def wait_for_batch(batch_id: str, timeout: float = 60.0) -> dict:
    """Block until a batch finishes (tests/embedders); returns :func:`get_batch`."""
    with _LOCK:
        job = _JOBS.get(batch_id)
        done = job["_done"] if job is not None else None
    if done is None:
        raise ValueError(f"Unknown or expired batch id: {batch_id}")
    if not done.wait(timeout):
        raise TimeoutError(f"Batch {batch_id} did not finish within {timeout} seconds.")
    return get_batch(batch_id)


def reset_batches() -> None:
    """Drop every job and shut down the worker pool (tests)."""
    global _EXECUTOR
    with _LOCK:
        _JOBS.clear()
        executor, _EXECUTOR = _EXECUTOR, None
    if executor is not None:
        executor.shutdown(wait=True)
