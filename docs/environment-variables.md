# Environment Variables

Complete reference for every environment variable the Aspose.Cells Cloud MCP
Server reads, where it is read, and what happens when it is missing, empty or
malformed.

## Configuration rules

Three rules apply to **every** variable below, and they explain most
"but I set it and nothing changed" reports:

1. **Empty string means unset.** Every reader uses `os.getenv(NAME) or fallback`
   (or `if value:`), so `MCP_FILE_TTL_HOURS=""` is equivalent to not setting it
   at all. No error is reported.
2. **Malformed values usually fall back silently, but not always.** Most
   variables degrade to their default on unparseable input; `MCP_PORT` is the
   one exception and crashes the process at startup. The per-variable notes
   below call this out.
3. **Function arguments beat the environment.** `run_server(transport=...)` and
   `run_server(client_id=..., client_secret=...)` take precedence over the
   corresponding variables — see [mcp_server.py:538](../mcp_server.py#L538).

### When each variable is read

| Read at | Variables |
| --- | --- |
| Process start (`run_server`) | `MCP_TRANSPORT`, `TRANSPORT`, `MCP_HOST`, `HOST`, `MCP_PORT`, `PORT`, `MCP_PATH`, `MCP_SSE_PATH`, `LOG_LEVEL` |
| Every tool call (client construction) | `ASPOSE_CLOUD_CLIENT_ID`, `ASPOSE_CLOUD_CLIENT_SECRET`, `ASPOSE_CLOUD_API_URL`, `MCP_CLOUD_TIMEOUT_SECONDS`, `MCP_CLOUD_CLIENT_CACHE` |
| Every cloud request (retry/backoff) | `MCP_CLOUD_RETRY_ATTEMPTS`, `MCP_CLOUD_RETRY_BASE_DELAY_SECONDS` |
| Every HTTP request (auth/limits) | `MCP_AUTH_MODE`, `MCP_API_KEY_HASHES`, `MCP_RATE_LIMIT_PER_MINUTE`, `MCP_DAILY_CALL_LIMIT`, `MCP_DAILY_BYTES_LIMIT` |
| Every signed handle (encode/decode) | `MCP_SIGNED_HANDLES`, `MCP_HANDLE_SECRET`, `MCP_DOWNLOAD_SECRET`, `ASPOSE_CLOUD_CLIENT_SECRET` |
| Every download link | `MCP_DOWNLOAD_SECRET`, `MCP_PUBLIC_BASE_URL` |
| Every upload/download size check | `MCP_MAX_UPLOAD_BYTES`, `MCP_MAX_OUTPUT_BYTES` |
| Every text-editing/read tool call (structure cache) | `MCP_STRUCTURE_CACHE_SIZE`, `MCP_STRUCTURE_CACHE_TTL_SECONDS` |
| Every batch submit/poll | `MCP_BATCH_MAX_OPERATIONS`, `MCP_BATCH_MAX_JOBS`, `MCP_BATCH_WORKERS`, `MCP_BATCH_TTL_SECONDS` |
| First use of the registry (once, then cached) | `MCP_STATE_DIR` |
| Every file registration (upload or conversion) | `MCP_FILE_TTL_HOURS` |

The first row means a transport/port change requires a restart. The second row
is why **missing credentials do not fail at startup** — see the warning under
Required.

## Required

| Variable | Default | Read by |
| --- | --- | --- |
| `ASPOSE_CLOUD_CLIENT_ID` | *(none)* | [core/utils/spreadsheet_util.py:72](../core/utils/spreadsheet_util.py#L72) |
| `ASPOSE_CLOUD_CLIENT_SECRET` | *(none)* | [core/utils/spreadsheet_util.py:73](../core/utils/spreadsheet_util.py#L73) |

Aspose Cloud credentials, created on the
[Aspose Cloud dashboard](https://dashboard.aspose.cloud/). All spreadsheet
processing happens in Aspose Cloud Storage and the Aspose.Cells Cloud REST API,
so the server is unusable without them.

> **These are read lazily, once per tool call — the server does not validate
> them at startup.** A missing or wrong credential produces a clean start, one
> masked log line (`client_id=ab****xy`), and then a failure on *every* tool
> call. To keep a pod with an unwired Secret out of the Service, the readiness
> route (`GET /cells/mcp/ready`) returns `503` while either variable is unset;
> liveness (`GET /cells/mcp/health`) stays `200` so a bad Secret does not cause
> a restart loop.

Credentials are never written to logs; only the masked form is ever printed
([mcp_server.py:20](../mcp_server.py#L20)).

## Cloud connection

| Variable | Default | Read by | Notes |
| --- | --- | --- | --- |
| `ASPOSE_CLOUD_API_URL` | SDK default (`https://api.aspose.cloud`) | [core/utils/spreadsheet_util.py:150](../core/utils/spreadsheet_util.py#L150) | Unset or empty both select the SDK default. This is the **base** URL only: the SDK appends its versioned path (`/v3.0/...`) to every request itself, so including `/v3.0` here produces `/v3.0/v3.0/...` and 404s. Must be an absolute `http(s)` URL; anything else raises `ValueError` before a client is built. The base URL is applied explicitly to each client's transport, so changing it builds a new client rather than reusing a process-wide singleton. |
| `MCP_CLOUD_TIMEOUT_SECONDS` | `300` | [core/utils/spreadsheet_util.py:13](../core/utils/spreadsheet_util.py#L13) | Upper bound, in seconds, on each Aspose Cloud HTTP call. Applied by wrapping the SDK's `call_api` with a default `_request_timeout`, and (for the OAuth exchange the SDK performs in its constructor) as a process-wide `socket.setdefaulttimeout` that is set once per value change rather than on every tool call. **`0` or a negative value disables the bound entirely** — a stalled backend then hangs the tool call forever. Unparseable values silently fall back to `300`. |

### Retries

| Variable | Default | Read by | Notes |
| --- | --- | --- | --- |
| `MCP_CLOUD_RETRY_ATTEMPTS` | `3` | [core/utils/cloud.py](../core/utils/cloud.py) | Total attempts for a cloud call that fails with `429`, `502`, `503`, `504` or a connection error. `1` disables retrying. |
| `MCP_CLOUD_RETRY_BASE_DELAY_SECONDS` | `0.5` | [core/utils/cloud.py](../core/utils/cloud.py) | Base for exponential backoff with jitter; a server `Retry-After` wins when it is longer. Mutating text-edit calls do **not** retry a lost connection (`retry_connection=False`), so an ambiguous timeout cannot double-apply an edit. |

### Caching

Both caches are pure optimisations: disabling either one changes only how many
round trips a tool call makes, never its result.

| Variable | Default | Read by | Notes |
| --- | --- | --- | --- |
| `MCP_CLOUD_CLIENT_CACHE` | enabled | [core/utils/spreadsheet_util.py:45](../core/utils/spreadsheet_util.py#L45) | Reuses one `CellsApi` per thread and per `(client_id, client_secret, base_url)` triple. Without it, every tool call constructs a client, and `CellsApi.__init__` performs an OAuth token fetch — an extra round trip per call. Clients are **thread-local** because the SDK mutates its token/header state on refresh, so sharing one across threads is not safe. Set to `0`, `false`, `no` or `off` to disable. Changing any credential or the base URL changes the key, so a new client is built automatically. |
| `MCP_STRUCTURE_CACHE_SIZE` | `4` | [core/edit.py:31](../core/edit.py#L31) | Maximum number of parsed workbook structures kept in an LRU. Text-editing, range-read and summary tools read the sheet list to validate `worksheet` and resolve a default range; with the cache, repeated calls on the same `file_uuid` perform one structure read instead of one per call. `0` disables; unparseable values fall back to `4`. |
| `MCP_STRUCTURE_CACHE_TTL_SECONDS` | `300` | [core/edit.py:32](../core/edit.py#L32) | Seconds a cached structure stays valid. Edits never rename sheets or move the used range, and save-as issues a new `file_uuid`, so a short TTL is safe; `0` disables. Unparseable values fall back to `300`. |

The structure cache is process-local and unbounded in time only by the TTL and
LRU, so it cannot grow without limit on a long-lived server. Range reads
(`read_range`) and worksheet summaries (`get_worksheet_summary`) share it with
the editing tools.

## Batch jobs

| Variable | Default | Read by | Notes |
| --- | --- | --- | --- |
| `MCP_BATCH_MAX_OPERATIONS` | `20` | [core/batch.py](../core/batch.py) | Maximum operations in one `submit_batch` call (1–200). Validated synchronously. |
| `MCP_BATCH_MAX_JOBS` | `50` | [core/batch.py](../core/batch.py) | Maximum retained jobs (1–1000). Finished jobs are evicted oldest-first, then expired ones; an all-running pool returns an error instead of growing. |
| `MCP_BATCH_WORKERS` | `2` | [core/batch.py](../core/batch.py) | Background worker threads (1–8). Each cloud call is bounded by `MCP_CLOUD_TIMEOUT_SECONDS`. |
| `MCP_BATCH_TTL_SECONDS` | `3600` | [core/batch.py](../core/batch.py) | How long a finished job stays queryable (60–86400). Batch state is in-process and is lost on restart. |

Each result is capped at 2 MiB: an operation that would exceed it fails with a
"run it directly" message instead of pinning the payload in the job store.

## Authentication and abuse limits

HTTP endpoints are anonymous by default. Because tool calls bill the Aspose
account, enable API keys before exposing the server to an untrusted network.

| Variable | Default | Read by | Notes |
| --- | --- | --- | --- |
| `MCP_AUTH_MODE` | `off` | [core/auth.py](../core/auth.py) | `off` or `apikey`. Any other non-empty value is treated as `apikey` (fail closed); readiness then fails if no key hash is configured. |
| `MCP_API_KEY_HASHES` | *(unset)* | [core/auth.py](../core/auth.py) | Comma-separated SHA-256 hex digests. Raw keys are never configured, logged or stored. Clients send `Authorization: Bearer <key>` or `X-API-Key: <key>`. |
| `MCP_RATE_LIMIT_PER_MINUTE` | `0` | [core/auth.py](../core/auth.py) | Per-key token-bucket request limit; excess returns `429` and `Retry-After`. `0` disables. |
| `MCP_DAILY_CALL_LIMIT` | `0` | [core/auth.py](../core/auth.py) | Per-key daily billable-request quota (HTTP requests other than probes, the client page and signed downloads); `0` disables. |
| `MCP_DAILY_BYTES_LIMIT` | `0` | [core/auth.py](../core/auth.py) | Per-key daily upload+download byte quota. Counts tool payloads and the raw upload/streaming-download routes; an upload or download that would cross the limit returns `429`. `0` disables. |

Health, readiness, version and client-page probes stay public so orchestrators
can probe without a key; download URLs remain protected by their own signature.
Every non-public response carries `X-Request-ID` (the incoming header is
preserved, otherwise one is generated).

## Files, streaming and portable handles

| Variable | Default | Read by | Notes |
| --- | --- | --- | --- |
| `MCP_MAX_UPLOAD_BYTES` | `67108864` (64 MiB) | [core/io.py](../core/io.py) | Body cap for `POST /cells/mcp/files`; larger bodies get `413`. `0` disables. |
| `MCP_MAX_OUTPUT_BYTES` | `67108864` (64 MiB) | [core/io.py](../core/io.py) | Cap on inline `download_file` and `convert` output. The temp file is sized before it is read, so an oversized artifact is rejected without buffering it. `0` disables. |
| `MCP_DOWNLOAD_SECRET` | derived from `ASPOSE_CLOUD_CLIENT_SECRET` | [core/files.py](../core/files.py) | HMAC secret for short-lived download tokens. Set explicitly when replicas must validate each other's URLs. |
| `MCP_PUBLIC_BASE_URL` | *(relative)* | [core/files.py](../core/files.py) | Absolute origin used in generated download URLs behind a proxy, e.g. `https://mcp.example.com`. |
| `MCP_SIGNED_HANDLES` | `off` | [core/handles.py](../core/handles.py) | Return `<uuid>.<payload>.<hmac>` handles that any replica sharing the secret can resolve without the SQLite registry. Bare uuids are still accepted. |
| `MCP_HANDLE_SECRET` | falls back to `MCP_DOWNLOAD_SECRET`, then the cloud client secret | [core/handles.py](../core/handles.py) | Signing key for portable handles. Readiness returns `503` when signed handles are enabled without a secret. |

## Inline Base64 payloads

| Variable | Default | Read by |
| --- | --- | --- |
| `MCP_MAX_INLINE_BYTES` | `67108864` (64 MiB) | [core/utils/spreadsheet_util.py:121](../core/utils/spreadsheet_util.py#L121) |

Every inline tool (`upload_file`, the `convert_*` tools, `get_spreadsheet_structure`)
accepts file content as Base64 text. The value is decoded **strictly** —
whitespace and a `data:...;base64,` prefix are tolerated, but a file path,
truncated payload or any other non-Base64 text raises `ValueError` before a cloud
call or registry row is created. The decoded size is capped by
`MCP_MAX_INLINE_BYTES`; raise it for very large workbooks, or set `0` to disable
the cap (the process then accepts whatever the transport delivers). Keep the
Ingress `client-max-body-size` at least ~4/3 of the cap, because Base64 enlarges
the payload by roughly a third.

## Transport and binding

| Variable | Default | Fallback variable | Read by |
| --- | --- | --- | --- |
| `MCP_TRANSPORT` | `stdio` | `TRANSPORT` | [mcp_server.py:542](../mcp_server.py#L542) |
| `MCP_HOST` | `0.0.0.0` | `HOST` | [mcp_server.py:551](../mcp_server.py#L551) |
| `MCP_PORT` | `8080` | `PORT` | [mcp_server.py:552](../mcp_server.py#L552) |
| `MCP_PATH` | `/mcp` | — | [mcp_server.py:553](../mcp_server.py#L553) |
| `MCP_SSE_PATH` | `/sse` | — | [mcp_server.py:554](../mcp_server.py#L554) |

- `MCP_TRANSPORT` accepts `stdio`, `streamable-http` or `sse` (matched
  case-insensitively, surrounding whitespace stripped). Anything else falls
  through to the `stdio` branch.
- `MCP_PATH` is used **only** by `streamable-http`; `MCP_SSE_PATH` **only** by
  `sse`. Setting the one that does not match the active transport has no effect.
- The `TRANSPORT` / `HOST` / `PORT` fallbacks exist for older deployments; prefer
  the `MCP_`-prefixed names.
- `MCP_HOST` and `MCP_PORT` are ignored for `stdio`, which does not listen on a
  socket.
- ⚠️ **`MCP_PORT` is the one variable that fails loudly.** It is parsed with
  `int()` with no guard, so `MCP_PORT=8080tcp` (or any non-integer) raises
  `ValueError` and the process exits at startup.

The server also answers these plain HTTP routes alongside the MCP endpoint,
independent of the transport ([mcp_server.py](../mcp_server.py)):

| Route | Response | Notes |
| --- | --- | --- |
| `GET /cells/mcp/health` | `{"status": "ok"}` | Liveness probe target (see the Deployment manifests); never checks credentials |
| `GET /cells/mcp/ready` | `{"status": "ok"}`, or `503 {"status": "error", ...}` | Readiness target: `503` while cloud credentials are unset, `apikey` mode has no key hash, or signed handles have no secret |
| `GET /cells/mcp/version` | `{"version": "..."}` | `__version__`, not the release tag |
| `GET /cells/mcp/client` | `text/html` | Browser client ([core/web/mcp_client.html](../core/web/mcp_client.html)) |
| `GET /cells/mcp/metrics` | Prometheus text | Tool/HTTP counters; no third-party dependency |
| `POST /cells/mcp/files` | `201 {"file_uuid": ..., "size_bytes": ...}` | Raw binary upload with `X-File-Name`; capped by `MCP_MAX_UPLOAD_BYTES` |
| `GET /cells/mcp/files/{file_uuid}` | File stream | Requires a valid short-lived `token` from `get_download_link` |

Their paths are not configurable and do **not** follow `MCP_PATH`: they are
registered as fixed `/cells/mcp/*` routes so they survive an Ingress that
forwards `/cells/mcp` without rewriting. Kubernetes probes connect to the pod
directly (no Ingress rewrite), so they must use the full `/cells/mcp/ready` and
`/cells/mcp/health` paths as well. `/cells/mcp/client` serves the page from the
same origin as the MCP endpoint, so the browser applies no cross-origin check and the page needs no
CORS configuration — it reads the `MCP_PATH` of the running deployment out of
the page and defaults its endpoint field to it. The page is package data of
`core.web`, so it ships in the wheel and works for pip installs as well as the
Docker images. If the file is missing (an incomplete install), the route returns
`404` with an explanation rather than an empty `200`.

## State and storage

| Variable | Default | Read by |
| --- | --- | --- |
| `MCP_STATE_DIR` | Platform user-data directory (`platformdirs.user_data_dir("aspose-cells-cloud-mcp")`); **both images set it** (`C:\state` on Windows, `/state` on Linux) | [core/storage.py:61](../core/storage.py#L61) |
| `MCP_FILE_TTL_HOURS` | unset → **files never expire** | [core/storage.py:185](../core/storage.py#L185) |

`MCP_STATE_DIR` holds `registry.db`, the SQLite database that maps each
`file_uuid` to the cloud object name and its metadata (provenance, timestamps,
TTL). The file *bytes* always live in Aspose Cloud Storage; only this small
metadata table is local.

- **In containers, mount a writable volume here.** Both images set this variable
  (`C:\state` on Windows via [Dockerfile](../Dockerfile), `/state` on Linux via
  [Dockerfile.Linux:54](../Dockerfile.Linux#L54)), so without a volume the
  database lands in the container's own writable layer: it survives a
  `docker restart`, but is destroyed when the container is **recreated** (`docker
  rm` then `run`, a pod reschedule or redeploy), which silently invalidates every
  `file_uuid` issued so far. Mount a volume at that path to keep handles valid.
  Outside the images the variable is unset by default, and the database goes to
  the platform user-data directory instead — same durability properties.
- **Both images ship a pre-created `registry.db`** (schema and indexes, no rows),
  so a bare `docker run` with no volume works out of the box and the server never
  has to infer a location. A volume mounted over that path shadows the baked
  file, which is harmless: `init()` recreates the schema on the empty volume.
- The directory is created if missing, and the database is created or migrated on
  first use. To pre-create or migrate it explicitly (for example, on a freshly
  mounted volume before the server starts), run
  `python scripts/init_registry_db.py` — see
  [scripts/init_registry_db.py](../scripts/init_registry_db.py).

`MCP_FILE_TTL_HOURS` expires a stored file that many hours after it was
**registered** — that is, from upload or conversion time, *not* from its last
use. Fractional values are accepted (the value is scaled by 3600). An
unparseable value silently means "never expire". A `ttl_seconds` argument to the
underlying registry API, where a caller supplies one, takes precedence over this
variable.

> **Expiry is best-effort cleanup, not guaranteed storage hygiene.** Expired rows
> are deleted locally, and each is first offered to a cloud-delete handler
> ([core/storage.py](../core/storage.py)); `cleanup_expired(dry_run=false)`
> performs the same sweep explicitly. Both are best-effort: a cloud failure is
> swallowed in the opportunistic GC path so local cleanup still proceeds. Treat
> the setting primarily as a bound on how long a handle resolves, and use
> `cleanup_expired` plus cloud-storage monitoring for cost control.

> Treat the TTL as **time-since-creation**, not sliding expiry: `expires_at` is
> `created_at + ttl`, and resolves update `last_used_at` without extending it.
> A handle that is used constantly still expires.

> Unset (the default) means nothing ever expires, so a `file_uuid` keeps working
> indefinitely. That is the safer default for a service whose callers may hold a
> handle for a long time; leaving it unset costs only a tiny amount of
> `registry.db` growth, since the cloud bytes are retained regardless (see the
> box above).

## Logging

| Variable | Default | Read by |
| --- | --- | --- |
| `LOG_LEVEL` | `INFO` | [mcp_server.py:30](../mcp_server.py#L30) |

Standard Python logging level names, resolved with
`getattr(logging, level, logging.INFO)`. ⚠️ **The name must be uppercase**:
`DEBUG` works, `debug` silently falls back to `INFO`, which can look like the
variable was ignored.

## Build-time only

These affect the image build, not the running server.

| Variable | Default | Location |
| --- | --- | --- |
| `PYTHON_IMAGE` | `python:3.10-slim` | [Dockerfile.Linux:19](../Dockerfile.Linux#L19) (declared as an `ARG`) |
| `PIP_INDEX_URL` | `https://pypi.org/simple` | [Dockerfile.Linux:30](../Dockerfile.Linux#L30) (declared as an `ARG`) |
| `PIP_NO_CACHE_DIR`, `PYTHONDONTWRITEBYTECODE`, `PYTHONUNBUFFERED` | Set in the image | [Dockerfile.Linux](../Dockerfile.Linux) |

Both are build arguments, so they only affect the builder — not the running
container. Pass them when neither Docker Hub nor PyPI is reachable from the
build host:

```bash
docker build -f Dockerfile.Linux \
  --build-arg PYTHON_IMAGE=internal.registry/mirror/python:3.10-slim \
  --build-arg PIP_INDEX_URL=https://pypi.tuna.tsinghua.edu.cn/simple \
  -t aspose-cells-cloud-mcp .
```

## Framework (FastMCP) variables

Not read by this codebase, but they change how the server starts. Both images
pre-set `FASTMCP_CHECK_FOR_UPDATES=off`.

| Variable | Default | Effect |
| --- | --- | --- |
| `FASTMCP_CHECK_FOR_UPDATES` | `stable` (FastMCP's own default) | `stable` \| `prerelease` \| `off`. **At `stable` the server calls `https://pypi.org/pypi/fastmcp/json` on startup** to print a "new version available" banner. On a cluster without egress to PyPI this delays or fails startup for no benefit, so the images set it to `off`. Note the value is the literal `off` — not `0` or `false`. |
| `FASTMCP_SHOW_SERVER_BANNER` | `true` | Set to `false` to suppress the ASCII startup banner in logs. Cosmetic only. |

## Removed — do not set

| Variable | Status |
| --- | --- |
| `MCP_AUTH_TOKEN`, `MCP_AUTH_ENFORCE` | Removed and intentionally not reused. Use `MCP_AUTH_MODE=apikey` plus `MCP_API_KEY_HASHES` (hashes, not raw keys). A leftover `auth-token` key in a Secret is ignored, and [tests/test_manifests.py:46](../tests/test_manifests.py#L46) asserts the manifests never wire these again. |

## Test and CI only

Not read by the server. Listed because the naming differs from the runtime
variables and mixing them up is easy — setting `CellsCloudClientId` inside a Pod
has no effect.

| Variable | Used by |
| --- | --- |
| `CellsCloudApiBaseUrl`, `CellsCloudClientId`, `CellsCloudClientSecret` | GitLab CI job variables ([.gitlab-ci.yml](../.gitlab-ci.yml)), mapped to the `ASPOSE_CLOUD_*` names by the integration tests |
| `ASPOSE_TEST_DATA_DIR` | Overrides the sample-workbook directory for integration tests |
| `SPREADSHEET_DATA_DIR` | Set by [tests/conftest.py](../tests/conftest.py) |
| `NO_PROXY` / `no_proxy` | Extended by the HTTP/Docker tests so loopback bypasses a local proxy |

## Examples

### Kubernetes

The manifests in [configuration/prod](../configuration/prod) and
[configuration/qa](../configuration/qa) wire the following:

```yaml
env:
  - name: MCP_TRANSPORT
    value: streamable-http
  - name: MCP_PATH
    value: /cells/mcp
  # registry.db lives here; must be a writable, mounted volume.
  - name: MCP_STATE_DIR
    value: C:\state            # Windows nodes; use /var/lib/cells-mcp on Linux
  # Credentials from a Secret — never inline values.
  - name: ASPOSE_CLOUD_CLIENT_ID
    valueFrom:
      secretKeyRef:
        name: cells-cloud-mcp-credentials
        key: ASPOSE_CLOUD_CLIENT_ID
  - name: ASPOSE_CLOUD_CLIENT_SECRET
    valueFrom:
      secretKeyRef:
        name: cells-cloud-mcp-credentials
        key: ASPOSE_CLOUD_CLIENT_SECRET
```

Create the Secret first (see [configuration/README.md](../configuration/README.md)):

```bash
kubectl -n cells create secret generic cells-cloud-mcp-credentials \
  --from-literal=ASPOSE_CLOUD_CLIENT_ID=<CLIENT_ID> \
  --from-literal=ASPOSE_CLOUD_CLIENT_SECRET=<CLIENT_SECRET>
```

`MCP_HOST` and `MCP_PORT` are intentionally omitted: the defaults (`0.0.0.0`,
`8080`) already match the container's port and the Service's `targetPort`.

`MCP_FILE_TTL_HOURS` is set to `"24"` in **qa only**, to exercise the expiry
path; it is deliberately commented out in **prod**, where expiring a handle buys
no storage back and only breaks long-lived workflows. If you enable it anywhere,
note the value must be quoted — Kubernetes rejects a bare integer for an env
value.

### Docker

```bash
docker run -d --name cells-mcp -p 8080:8080 \
  -e MCP_TRANSPORT=streamable-http \
  -e MCP_PATH=/mcp \
  -e MCP_STATE_DIR=/state \
  -v cells-mcp-state:/state \
  -e ASPOSE_CLOUD_CLIENT_ID=xxxxxx \
  -e ASPOSE_CLOUD_CLIENT_SECRET=yyyyyy \
  aspose-cells-cloud-mcp
# MCP endpoint http://localhost:8080/mcp, health check at /cells/mcp/health
```

### stdio

Only the credentials are needed; every other variable keeps its default:

```bash
export ASPOSE_CLOUD_CLIENT_ID=xxxxxx
export ASPOSE_CLOUD_CLIENT_SECRET=yyyyyy
aspose-cells-cloud-mcp
```

## Quick summary

- **Required:** `ASPOSE_CLOUD_CLIENT_ID`, `ASPOSE_CLOUD_CLIENT_SECRET`.
- **In containers:** mount a writable volume at the state directory the image
  sets (`C:\state` / `/state`). Both images already set `MCP_STATE_DIR` and bake
  in a ready `registry.db`, so a bare `docker run` works — but an unmounted
  `emptyDir`, or no volume at all, invalidates every issued `file_uuid` when the
  container/pod is recreated.
- **Considered but not recommended by default:** `MCP_FILE_TTL_HOURS`. It only
  expires handles; it frees no cloud storage, so leave it unset unless you
  specifically want to bound `registry.db` growth.
- **Set when needed:** `ASPOSE_CLOUD_API_URL` (non-default endpoint),
  `MCP_CLOUD_TIMEOUT_SECONDS` (non-default bound).
- **Everything else has a working default.**
