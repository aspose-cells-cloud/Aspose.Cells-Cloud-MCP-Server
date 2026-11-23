"""HTTP-endpoint tests for the MCP server (in-process, hermetic).

Every endpoint a client/probe can hit over the ``streamable-http`` transport is
exercised against the real FastMCP ASGI app (``mcp.http_app``) via Starlette's
``TestClient`` — no subprocess, no network, no credentials. Bearer
authentication was removed, so all endpoints are served anonymously:

- ``GET /cells/mcp/health``   -> 200 ``{"status": "ok"}`` (liveness)
- ``GET /cells/mcp/ready``    -> 200 when credentials are set, else 503
- ``GET /cells/mcp/version``  -> 200 ``{"version": __version__}``
- ``GET /cells/mcp/client``   -> 200 text/html (the browser client, same-origin)
- ``GET|POST /mcp`` -> request reaches the MCP app with no auth header
- full JSON-RPC ``initialize`` over HTTP -> 200
"""
import re
from pathlib import Path

import pytest
from starlette.testclient import TestClient

import mcp_server as s

MCP_PATH = "/mcp"

INITIALIZE = {
    "jsonrpc": "2.0",
    "id": 1,
    "method": "initialize",
    "params": {
        "protocolVersion": "2025-03-26",
        "capabilities": {},
        "clientInfo": {"name": "pytest", "version": "0"},
    },
}


@pytest.fixture
def client():
    """TestClient against the real streamable-http ASGI app the server would run."""
    with TestClient(
        s.mcp.http_app(transport="streamable-http", path=MCP_PATH)
    ) as c:
        yield c


# --- public endpoints -------------------------------------------------------

def test_health_is_public_and_ok(client):
    r = client.get("/cells/mcp/health")
    assert r.status_code == 200
    assert r.json() == {"status": "ok"}


def test_readiness_is_ok_when_credentials_are_configured(client, monkeypatch):
    monkeypatch.setenv("ASPOSE_CLOUD_CLIENT_ID", "cid")
    monkeypatch.setenv("ASPOSE_CLOUD_CLIENT_SECRET", "csecret")
    r = client.get("/cells/mcp/ready")
    assert r.status_code == 200
    assert r.json() == {"status": "ok"}


def test_readiness_reports_missing_credentials(client, monkeypatch):
    # A Secret wiring mistake must keep the pod out of the Service (503) rather
    # than let it serve traffic that fails every tool call.
    monkeypatch.delenv("ASPOSE_CLOUD_CLIENT_ID", raising=False)
    monkeypatch.setenv("ASPOSE_CLOUD_CLIENT_SECRET", "csecret")
    r = client.get("/cells/mcp/ready")
    assert r.status_code == 503
    assert r.json() == {"status": "error", "missing": ["ASPOSE_CLOUD_CLIENT_ID"]}


def test_readiness_does_not_depend_on_credentials_for_liveness(client, monkeypatch):
    # /health stays 200 even when credentials are missing so a bad Secret does
    # not cause the kubelet to restart-loop the pod.
    monkeypatch.delenv("ASPOSE_CLOUD_CLIENT_ID", raising=False)
    monkeypatch.delenv("ASPOSE_CLOUD_CLIENT_SECRET", raising=False)
    assert client.get("/cells/mcp/health").status_code == 200
    assert client.get("/cells/mcp/ready").status_code == 503


def test_version_is_public_and_matches_module_version(client):
    r = client.get("/cells/mcp/version")
    assert r.status_code == 200
    assert r.json() == {"version": s.__version__}


# --- anonymous access on the MCP endpoint -----------------------------------

def test_mcp_endpoint_is_open_without_any_credentials(client):
    # FastMCP answers a bare GET with 406 (it wants MCP Accept headers): a 401
    # would mean the app was guarded. Any status other than 401/403 proves the
    # request reached the app anonymously.
    r = client.get(MCP_PATH)
    assert r.status_code not in (401, 403)
    r2 = client.post(MCP_PATH, json={})
    assert r2.status_code not in (401, 403)


def test_initialize_over_http_succeeds_anonymously(client):
    r = client.post(
        MCP_PATH,
        json=INITIALIZE,
        headers={"Accept": "application/json, text/event-stream"},
    )
    assert r.status_code == 200
    assert '"jsonrpc":"2.0"' in r.text
    assert "serverInfo" in r.text or "protocolVersion" in r.text


# --- browser client page ----------------------------------------------------
# GET /cells/mcp/client serves core/web/mcp_client.html from this server so the page is
# SAME-ORIGIN with the MCP endpoint and CORS never applies. These tests pin the
# substitution that keeps the page pointing at the right path, because a silent
# failure there would still render a working-looking page that targets the
# wrong endpoint.

META_RE = re.compile(r'<meta\s+name="mcp-path"\s+content="([^"]*)"')


def _meta_path(body: str) -> str:
    m = META_RE.search(body)
    assert m, "client page has no mcp-path meta tag"
    return m.group(1)


def test_client_page_is_served_as_html(client):
    r = client.get("/cells/mcp/client")
    assert r.status_code == 200
    assert r.headers["content-type"].startswith("text/html")


def test_client_page_is_the_file_on_disk(client):
    """Only the meta tag is rewritten — there is no second copy to drift."""
    on_disk = (Path(s.__file__).resolve().parent / "core" / "web" / "mcp_client.html").read_text(encoding="utf-8")

    def normalize(body: str) -> str:
        return META_RE.sub("PATH", body, count=1)

    assert normalize(client.get("/cells/mcp/client").text) == normalize(on_disk)


def test_client_page_defaults_to_this_deployment_mcp_path(client, monkeypatch):
    monkeypatch.setenv("MCP_PATH", "/cells/mcp")
    assert _meta_path(client.get("/cells/mcp/client").text) == "/cells/mcp"


def test_client_page_falls_back_to_the_default_path(client, monkeypatch):
    monkeypatch.delenv("MCP_PATH", raising=False)
    assert _meta_path(client.get("/cells/mcp/client").text) == "/mcp"


def test_client_page_never_leaks_the_placeholder(client, monkeypatch):
    """If the substitution ever stops matching, the page must not advertise a
    literal __MCP_PATH__ as the endpoint to connect to."""
    monkeypatch.setenv("MCP_PATH", "/cells/mcp")
    assert "__MCP_PATH__" not in _meta_path(client.get("/cells/mcp/client").text)


def test_client_page_reports_a_missing_file(client, monkeypatch):
    """An incomplete install (core/web/mcp_client.html missing) must read as a
    clear 404, not an empty 200 that looks like a broken page."""
    monkeypatch.setattr(s, "_CLIENT_PAGE", Path("/nonexistent/mcp_client.html"))
    r = client.get("/cells/mcp/client")
    assert r.status_code == 404
    assert r.json()["error"] == "client page unavailable"


# --- observability ----------------------------------------------------------

def test_metrics_route_renders_prometheus_text(client):
    r = client.get("/cells/mcp/metrics")
    assert r.status_code == 200
    assert r.headers["content-type"].startswith("text/plain")
    assert "# TYPE mcp_tool_calls_total counter" in r.text
    assert "mcp_http_requests_total" in r.text


# --- direct upload ----------------------------------------------------------

def test_upload_route_requires_a_non_empty_body(client):
    r = client.post("/cells/mcp/files", content=b"")
    assert r.status_code == 400


def test_upload_route_accepts_raw_bytes(client, monkeypatch):
    seen = {}

    def fake_upload(body, name):
        seen["body"], seen["name"] = body, name
        return "uuid-from-route"

    monkeypatch.setattr(s.core.io, "upload_file_bytes", fake_upload)
    r = client.post("/cells/mcp/files", content=b"raw-bytes",
                    headers={"X-File-Name": "book.xlsx"})
    assert r.status_code == 201
    assert r.json() == {"file_uuid": "uuid-from-route", "size_bytes": 9}
    assert seen == {"body": b"raw-bytes", "name": "book.xlsx"}


def test_upload_route_honours_the_size_cap(client, monkeypatch):
    monkeypatch.setenv("MCP_MAX_UPLOAD_BYTES", "2")
    r = client.post("/cells/mcp/files", content=b"abc")
    assert r.status_code == 413


# --- streaming download -----------------------------------------------------

def test_download_stream_rejects_a_bad_token(client):
    r = client.get("/cells/mcp/files/abc?token=not-a-token")
    assert r.status_code == 403


def test_download_stream_serves_a_valid_token(client, monkeypatch, tmp_path):
    monkeypatch.setenv("MCP_DOWNLOAD_SECRET", "unit-secret")
    source = tmp_path / "artifact.bin"
    source.write_bytes(b"streamed-bytes")
    handle = {"uuid": "u1", "folder": "u1", "name": "artifact.bin",
              "original_name": "artifact.bin"}
    monkeypatch.setattr(s.core.storage, "resolve", lambda uuid: handle)
    monkeypatch.setattr(s.core.files, "download_to_temp", lambda h: str(source))
    token, _ = s.core.files.make_download_token("u1")
    r = client.get(f"/cells/mcp/files/u1?token={token}")
    assert r.status_code == 200
    assert r.content == b"streamed-bytes"
    assert "artifact.bin" in r.headers["content-disposition"]
    assert not source.exists()  # BackgroundTask cleaned up the temp file
