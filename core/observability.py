"""
<copyright company="Aspose" file="core/observability.py">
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

Dependency-free metrics and tool-call instrumentation.

Counters are kept in-process (this server runs one replica because its registry
is SQLite) and rendered in Prometheus text format by ``/cells/mcp/metrics``.
The middleware records every MCP tool call — name, outcome, duration and the
approximate payload size in both directions — so operators can see which tools
are hot, slow or failing without parsing free-form logs.

Nothing here records arguments or results: only sizes and names, so workbook
contents and credentials never reach the metrics endpoint.
"""

from __future__ import annotations

import json
import re
import threading
import time
from collections import defaultdict

from fastmcp.server.middleware import Middleware

# Bound metric cardinality: HTTP paths and tool names are attacker-influenced
# (any URL path reaches the auth middleware; any tools/call name reaches the
# tool middleware). Without these caps a scanner or a misbehaving client can
# grow the process and /metrics output without limit.
_MAX_HTTP_SERIES = 200
_MAX_TOOL_SERIES = 100
_SAFE_PATH_SEGMENT = re.compile(r"^[A-Za-z0-9._~-]{1,64}$")
_HEX_ID_SEGMENT = re.compile(r"^(?:[0-9a-fA-F]{16,64}|[0-9a-fA-F-]{36})$")

_LOCK = threading.Lock()


def _metric_path(path: str) -> str:
    """Normalize a request path so per-file ids do not create new series.

    UUIDs and signed handles become ``{id}``; any segment with unusual
    characters/length is collapsed too. The result is still path-shaped, so a
    real route remains recognizable in the exposition.
    """
    segments = (path or "/").split("/")
    normalized = []
    for seg in segments:
        if not seg:
            # Preserve leading/trailing/double slashes; an empty segment is
            # structural, not an id.
            normalized.append(seg)
        elif ("." in seg or _HEX_ID_SEGMENT.fullmatch(seg)
              or not _SAFE_PATH_SEGMENT.fullmatch(seg)):
            normalized.append("{id}")
        else:
            normalized.append(seg)
    return "/".join(normalized)[:200]


_TOOL_CALLS: dict[tuple[str, str], int] = defaultdict(int)
_TOOL_DURATION: dict[str, list[float]] = defaultdict(lambda: [0.0, 0.0])  # [count, sum]
_TOOL_BYTES: dict[tuple[str, str], int] = defaultdict(int)
_HTTP_REQUESTS: dict[tuple[str, str, int], int] = defaultdict(int)
_HTTP_DURATION: dict[tuple[str, str], list[float]] = defaultdict(lambda: [0.0, 0.0])
_REJECTIONS: dict[str, int] = defaultdict(int)
_GAUGES: dict[str, float] = {}


def record_tool_call(tool: str, status: str, duration: float,
                     in_bytes: int = 0, out_bytes: int = 0) -> None:
    tool = tool or "unknown"
    with _LOCK:
        if tool not in _TOOL_DURATION and len(_TOOL_DURATION) >= _MAX_TOOL_SERIES:
            tool = "other"
        _TOOL_CALLS[(tool, status)] += 1
        bucket = _TOOL_DURATION[tool]
        bucket[0] += 1
        bucket[1] += max(0.0, duration)
        if in_bytes:
            _TOOL_BYTES[(tool, "in")] += in_bytes
        if out_bytes:
            _TOOL_BYTES[(tool, "out")] += out_bytes


def record_http_request(method: str, path: str, status: int, duration: float) -> None:
    path = _metric_path(path)
    with _LOCK:
        key = (method, path, status)
        if key not in _HTTP_REQUESTS and len(_HTTP_REQUESTS) >= _MAX_HTTP_SERIES:
            key = ("OTHER", "other", status)
        _HTTP_REQUESTS[key] += 1
        duration_key = (method, path)
        if duration_key not in _HTTP_DURATION and len(_HTTP_DURATION) >= _MAX_HTTP_SERIES:
            duration_key = ("OTHER", "other")
        bucket = _HTTP_DURATION[duration_key]
        bucket[0] += 1
        bucket[1] += max(0.0, duration)


def record_rejection(reason: str) -> None:
    with _LOCK:
        _REJECTIONS[reason] += 1


def set_gauge(name: str, value: float) -> None:
    with _LOCK:
        _GAUGES[name] = float(value)


def reset() -> None:
    """Clear every counter (tests, or a deliberate metrics reset)."""
    with _LOCK:
        _TOOL_CALLS.clear()
        _TOOL_DURATION.clear()
        _TOOL_BYTES.clear()
        _HTTP_REQUESTS.clear()
        _HTTP_DURATION.clear()
        _REJECTIONS.clear()
        _GAUGES.clear()


def _escape(value: str) -> str:
    return str(value).replace("\\", "\\\\").replace("\n", "\\n").replace('"', '\\"')


def _labels(**labels: object) -> str:
    return "{" + ",".join(f'{k}="{_escape(v)}"' for k, v in labels.items()) + "}"


def render_prometheus() -> str:
    """Snapshot every counter in Prometheus text exposition format."""
    lines: list[str] = []

    def counter(name: str, help_text: str, samples) -> None:
        lines.append(f"# HELP {name} {help_text}")
        lines.append(f"# TYPE {name} counter")
        for labels, value in samples:
            lines.append(f"{name}{labels} {value}")

    with _LOCK:
        tool_calls = dict(_TOOL_CALLS)
        tool_duration = {k: list(v) for k, v in _TOOL_DURATION.items()}
        tool_bytes = dict(_TOOL_BYTES)
        http_requests = dict(_HTTP_REQUESTS)
        http_duration = {k: list(v) for k, v in _HTTP_DURATION.items()}
        rejections = dict(_REJECTIONS)
        gauges = dict(_GAUGES)

    counter("mcp_tool_calls_total", "MCP tool invocations.",
            ((_labels(tool=t, status=s), n) for (t, s), n in sorted(tool_calls.items())))
    counter("mcp_tool_bytes_total", "Approximate MCP tool payload bytes.",
            ((_labels(tool=t, direction=d), n) for (t, d), n in sorted(tool_bytes.items())))
    counter("mcp_http_requests_total", "HTTP requests handled by the ASGI app.",
            ((_labels(method=m, path=p, status=s), n)
             for (m, p, s), n in sorted(http_requests.items())))
    counter("mcp_rejections_total", "Requests rejected by auth/rate/quota checks.",
            ((_labels(reason=r), n) for r, n in sorted(rejections.items())))

    lines.append("# HELP mcp_tool_duration_seconds Cumulative MCP tool execution time.")
    lines.append("# TYPE mcp_tool_duration_seconds summary")
    for tool, (count, total) in sorted(tool_duration.items()):
        lines.append(f"mcp_tool_duration_seconds_sum{_labels(tool=tool)} {total:.6f}")
        lines.append(f"mcp_tool_duration_seconds_count{_labels(tool=tool)} {int(count)}")

    lines.append("# HELP mcp_http_request_duration_seconds Cumulative HTTP request time.")
    lines.append("# TYPE mcp_http_request_duration_seconds summary")
    for (method, path), (count, total) in sorted(http_duration.items()):
        labels = _labels(method=method, path=path)
        lines.append(f"mcp_http_request_duration_seconds_sum{labels} {total:.6f}")
        lines.append(f"mcp_http_request_duration_seconds_count{labels} {int(count)}")

    for name, value in sorted(gauges.items()):
        lines.append(f"# HELP {name} Gauge.")
        lines.append(f"# TYPE {name} gauge")
        lines.append(f"{name} {value}")

    lines.append("")
    return "\n".join(lines)


def _result_size(result) -> int:
    """Approximate serialized size of a tool result (content text only)."""
    if result is None:
        return 0
    try:
        content = getattr(result, "content", None)
        if content:
            total = 0
            for item in content:
                text = getattr(item, "text", None)
                if text is not None:
                    total += len(str(text).encode("utf-8", "replace"))
                else:
                    data = getattr(item, "data", None)
                    if data is not None:
                        total += len(data if isinstance(data, (bytes, bytearray)) else str(data).encode())
            return total
        structured = getattr(result, "structured_content", None)
        if structured is not None:
            return len(json.dumps(structured, default=str).encode("utf-8", "replace"))
    except Exception:  # metrics must never break a tool call
        return 0
    return 0


class ToolMetricsMiddleware(Middleware):
    """FastMCP middleware that times every tool call and attributes its bytes."""

    async def on_call_tool(self, context, call_next):
        message = getattr(context, "message", None)
        tool = getattr(message, "name", None) or "unknown"
        arguments = getattr(message, "arguments", None) or {}
        try:
            in_bytes = len(json.dumps(arguments, default=str).encode("utf-8", "replace"))
        except Exception:
            in_bytes = 0

        start = time.perf_counter()
        result = None
        status = "ok"
        try:
            result = await call_next(context)
            if getattr(result, "is_error", False) or getattr(result, "isError", False):
                status = "error"
            return result
        except BaseException:
            status = "error"
            raise
        finally:
            duration = time.perf_counter() - start
            out_bytes = _result_size(result)
            record_tool_call(tool, status, duration, in_bytes, out_bytes)
            try:
                from core import auth
                auth.record_bytes(auth.current_identity(), in_bytes + out_bytes)
            except Exception:
                pass
