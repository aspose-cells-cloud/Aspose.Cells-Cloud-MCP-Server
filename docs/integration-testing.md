# Integration Testing Guide

This guide explains how to run the integration test suites for the
Aspose.Cells Cloud MCP Server: what each suite targets, which environment
variables it needs, and how to execute it locally and in CI.

## Test Architecture

The suite is split by **pytest markers**, and the default run is hermetic:

| Marker | Needs | What it exercises | Run by default |
|--------|-------|-------------------|----------------|
| *(none)* | nothing | Unit tests: core logic, HTTP routes (in-process), manifest checks | ✅ yes |
| `integration` | Live Aspose Cloud credentials | Real cloud conversions over stdio / HTTP, against local, QA or prod | ❌ no |
| `docker` | A running MCP container | Full workflow through a containerized server | ❌ no |

The Docker tests carry **both** markers, so `-m integration` includes them.
Use `-m "integration and not docker"` to exclude them, or `-m docker` alone.

`pyproject.toml` sets this default:

```toml
addopts = "-m 'not integration and not docker'"
testpaths = ["tests"]
```

So `python -m pytest` never touches the network, the cloud, or a container.

### Integration test files

| File | Target | Credentials source |
|------|--------|--------------------|
| `tests/test_cells_cloud_mcp_stdio.py` | Spawns `mcp_server.py` as a **stdio subprocess** via `fastmcp.Client` + `StdioTransport` | Passed to the subprocess as env vars from `CellsCloudApiBaseUrl` / `CellsCloudClientId` / `CellsCloudClientSecret` |
| `tests/test_cells_cloud_mcp_http.py` | A **local HTTP server** at `http://127.0.0.1:8080/mcp` | The server's own environment (started with credentials set) |
| `tests/test_cells_cloud_mcp_qa.py` | The deployed **QA** endpoint `https://cells-mcp.qa.aspose.cloud/cells/mcp` | The deployed service's Secret |
| `tests/test_cells_cloud_mcp_prod.py` | The deployed **prod** endpoint `http://api.aspose.cloud/cells/mcp` | The deployed service's Secret |
| `tests/test_cells_cloud_mcp_docker.py` | A **container** at `http://127.0.0.1:28080/cells/mcp` | The container's env |

All suites assert the same basics: the tool list contains the expected tools
(e.g. `convert` and `edit_text`) and a real conversion returns a valid file. Each
suite currently collects 8–9 workflow tests (full workflow, PDF/CSV/JSON/ODS
conversion, upload–save–download, structure inspection, edit).

> **Note:** the Docker suite is marked with **both** `integration` and `docker`
> (`tests/test_cells_cloud_mcp_docker.py`). `pytest -m integration` therefore
> also tries to run the Docker tests and will fail on connection refused if no
> container is running. Use `pytest -m "integration and not docker"` to run only
> the credential/endpoint suites, or `-m docker` for the container suite alone.

## Prerequisites

1. **Python environment**

   ```bash
   pip install -r requirements.txt
   pip install -e ".[dev]"
   ```

   Or with `uv`:

   ```bash
   uv run python -m pytest
   ```

2. **Aspose Cloud credentials** — a Client ID and Client Secret from the
   [Aspose Cloud Dashboard](https://dashboard.aspose.cloud/), with a Cells
   subscription and quota.

3. **Sample workbooks** — generate the fixtures if `tests/fixtures/` is empty:

   ```bash
   python tests/generate_fixtures.py
   ```

   This is stdlib-only and needs no network. It writes `Book1.xlsx`,
   `BookText.xlsx` and `BookText.ods` into `tests/fixtures/`. To use your own
   samples instead, point `ASPOSE_TEST_DATA_DIR` at another directory containing
   files with the same names.

> Converted/downloaded outputs are written to `tests/data/` (gitignored), so a
> run never leaves artifacts in the repository root.

## Running the Tests

### 1. Hermetic unit tests (default)

No credentials, no network:

```bash
python -m pytest
```

This covers the HTTP endpoint tests (`tests/server/test_http_endpoints.py`),
manifest consistency checks (`tests/test_manifests.py`), and the core unit
tests.

### 2. Integration over stdio

The most self-contained integration suite: it starts `mcp_server.py` itself as
a subprocess, so no server or cluster is needed.

```bash
# Linux / macOS / Git Bash
export CellsCloudApiBaseUrl="https://api.aspose.cloud"
export CellsCloudClientId="<CLIENT_ID>"
export CellsCloudClientSecret="<CLIENT_SECRET>"

python -m pytest -m integration tests/test_cells_cloud_mcp_stdio.py -v
```

```powershell
# Windows PowerShell
$env:CellsCloudApiBaseUrl   = "https://api.aspose.cloud"
$env:CellsCloudClientId     = "<CLIENT_ID>"
$env:CellsCloudClientSecret = "<CLIENT_SECRET>"

python -m pytest -m integration tests/test_cells_cloud_mcp_stdio.py -v
```

`CellsCloudApiBaseUrl` is optional; omit it to use the SDK default
(`https://api.aspose.cloud/v4.0`).

### 3. Integration against a local HTTP server

Start the server in one terminal with the streamable-http transport:

```bash
export ASPOSE_CLOUD_CLIENT_ID="<CLIENT_ID>"
export ASPOSE_CLOUD_CLIENT_SECRET="<CLIENT_SECRET>"
export MCP_TRANSPORT=streamable-http
export MCP_PATH=/mcp
export MCP_PORT=8080

python mcp_server.py
```

Then, in another terminal, run the HTTP suite:

```bash
python -m pytest -m integration tests/test_cells_cloud_mcp_http.py -v
```

The test connects to `http://127.0.0.1:8080/mcp`. The file also adds
`127.0.0.1` / `localhost` to `NO_PROXY`, so a local HTTP proxy (Clash, V2Ray,
…) does not intercept loopback traffic.

### 4. Integration against QA

Requires network access to the deployed QA service; credentials live in the QA
deployment's Kubernetes Secret, so nothing is passed from the test host:

```bash
python -m pytest -m integration tests/test_cells_cloud_mcp_qa.py -v
```

Target: `https://cells-mcp.qa.aspose.cloud/cells/mcp`

### 5. Integration against prod

Same as QA, against the production endpoint. **This consumes real production
quota — run it deliberately, not as part of routine local checks.**

```bash
python -m pytest -m integration tests/test_cells_cloud_mcp_prod.py -v
```

Target: `http://api.aspose.cloud/cells/mcp`

### 6. Integration against a Docker container

Build and run the image (the container already sets `MCP_TRANSPORT`,
`MCP_PATH` and `MCP_STATE_DIR`; credentials are required):

```bash
docker build -f Dockerfile.Linux -t aspose-cells-cloud-mcp .

docker run -d --name cells-mcp-test \
  -p 28080:8080 \
  -e ASPOSE_CLOUD_CLIENT_ID="<CLIENT_ID>" \
  -e ASPOSE_CLOUD_CLIENT_SECRET="<CLIENT_SECRET>" \
  -v cells-mcp-state:/state \
  aspose-cells-cloud-mcp
```

Wait for the health endpoint, then run the suite:

```bash
curl -f http://127.0.0.1:28080/cells/mcp/health

python -m pytest -m docker tests/test_cells_cloud_mcp_docker.py -v
```

Target: `http://127.0.0.1:28080/cells/mcp`. Tear down afterwards with
`docker rm -f cells-mcp-test`.

## Environment Variables

The integration suites use the CI-style variable names and map them to the
runtime `ASPOSE_CLOUD_*` names:

| Variable | Required by | Notes |
|----------|-------------|-------|
| `CellsCloudClientId` | stdio suite (passed to the subprocess as `ASPOSE_CLOUD_CLIENT_ID`) | Aspose Cloud Client ID |
| `CellsCloudClientSecret` | stdio suite (passed as `ASPOSE_CLOUD_CLIENT_SECRET`) | Aspose Cloud Client Secret |
| `CellsCloudApiBaseUrl` | stdio suite (optional) | Overrides `ASPOSE_CLOUD_API_URL` |
| `ASPOSE_TEST_DATA_DIR` | any suite | Overrides the fixture directory (default `tests/fixtures/`) |
| `NO_PROXY` / `no_proxy` | HTTP / Docker suites | Extended automatically to include loopback |

The HTTP, QA, prod and Docker suites take credentials from the **server side**
(the local server's env, the deployed Secret, or the container's env), not from
the test process.

Do not confuse the two families: setting `CellsCloudClientId` inside a Pod has
no effect — the server reads `ASPOSE_CLOUD_CLIENT_ID`. See
[environment-variables.md](environment-variables.md#test-and-ci-only).

## CI

The GitLab pipeline (`.gitlab-ci.yml`) has two jobs:

| Job | Trigger | Command |
|-----|---------|---------|
| `unit_test_job` | every pipeline | `python -m pytest -q --cov=mcp_server --cov=core --cov-report=term --cov-report=xml:coverage.xml` |
| `integration_test_job` | **manual** (`when: manual`, `allow_failure: true`) | `python -m pytest -q -m integration tests/test_cells_cloud_mcp_stdio.py` |

The integration job reads `CellsCloudApiBaseUrl`, `CellsCloudClientId` and
`CellsCloudClientSecret` from **Settings → CI/CD → Variables** in GitLab. It
runs only the stdio suite: it is self-contained (the job spawns the server
itself) and does not depend on a deployed environment.

## Troubleshooting

| Symptom | Likely cause | Fix |
|---------|--------------|-----|
| Integration tests are skipped / not collected | Default `addopts` excludes them | Pass `-m integration` (or `-m docker`) |
| `Expecting 'convert' tool to be registered` | Server failed to start or wrong endpoint | Check the server log; verify `MCP_PATH` and the port |
| Conversion fails on every call | Missing / wrong credentials | Set `CellsCloudClientId` / `CellsCloudClientSecret`; confirm the quota on the dashboard |
| `502 Bad Gateway` on loopback | Local HTTP proxy intercepting `127.0.0.1` | The tests add loopback to `NO_PROXY`; confirm `NO_PROXY` is not overridden by your shell |
| Empty Base64 input warnings ("Do not get book1.xlsx") | Fixtures missing | Run `python tests/generate_fixtures.py` |
| QA / prod suite times out | No network egress, or the service is down | Check `curl https://cells-mcp.qa.aspose.cloud/cells/mcp/health` |
| Docker suite connection refused | Container not ready | Wait for `curl -f http://127.0.0.1:28080/cells/mcp/health` before running |

## See Also

- [Deployment Guide](deployment.md)
- [Environment Variables](environment-variables.md)
- [Main README — Testing](../README.md#testing)
