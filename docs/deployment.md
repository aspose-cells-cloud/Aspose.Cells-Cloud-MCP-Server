# Deployment Guide

This guide covers deploying the Aspose.Cells Cloud MCP Server to Kubernetes,
including environment-specific configuration and Secret management.

## Prerequisites

- Kubernetes cluster with Windows nodes (for Windows container images) or Linux nodes
- `kubectl` configured to access your cluster
- Aspose Cloud credentials (Client ID and Client Secret) from the
  [Aspose Cloud Dashboard](https://dashboard.aspose.cloud/)
- Container image pushed to your registry

## Quick Start

```bash
# 1. Create the credentials Secret
kubectl create secret generic cells-cloud-mcp-credentials \
  --namespace cells \
  --from-literal=client-id=<YOUR_CLIENT_ID> \
  --from-literal=client-secret=<YOUR_CLIENT_SECRET>

# 2. Deploy the service
kubectl apply -f configuration/<env>/cells-cloud-mcp-deployment.yaml
kubectl apply -f configuration/<env>/cells-cloud-mcp-service.yaml
kubectl apply -f configuration/<env>/cells-cloud-mcp-ingress.yaml
```

Where `<env>` is `prod` or `qa`.

## Kubernetes Secret Management

### Creating the Secret

The server requires Aspose Cloud credentials stored as a Kubernetes Secret.
**Never commit credentials to version control.**

```bash
kubectl -n cells create secret generic cells-cloud-mcp-credentials \
  --from-literal=client-id=<CLIENT_ID> \
  --from-literal=client-secret=<CLIENT_SECRET>
```

### Secret Key Names

Both prod and qa environments use **identical key names**:

| Secret Key | Environment Variable | Description |
|------------|---------------------|-------------|
| `client-id` | `ASPOSE_CLOUD_CLIENT_ID` | Aspose Cloud Client ID |
| `client-secret` | `ASPOSE_CLOUD_CLIENT_SECRET` | Aspose Cloud Client Secret |

This consistency allows the same Secret to be used across environments.

### Rotating Credentials

When Aspose Cloud credentials need rotation:

```bash
# Delete the old Secret
kubectl -n cells delete secret cells-cloud-mcp-credentials

# Recreate with new credentials
kubectl -n cells create secret generic cells-cloud-mcp-credentials \
  --from-literal=client-id=<NEW_CLIENT_ID> \
  --from-literal=client-secret=<NEW_CLIENT_SECRET>

# Restart pods to pick up the new Secret
kubectl -n cells rollout restart deployment cells-cloud-mcp-server
```

### Verifying the Secret

```bash
# Check Secret exists
kubectl -n cells get secret cells-cloud-mcp-credentials

# Verify keys (values are base64-encoded)
kubectl -n cells get secret cells-cloud-mcp-credentials -o yaml
```

## Environment Differences

### Overview

| Setting | Production (`prod`) | QA (`qa`) |
|---------|--------------------|-----------|
| `MCP_FILE_TTL_HOURS` | unset (never expire) | `24` (24 hours) |
| Image tag | `26.11.1` (pinned) | `26.11.1` |
| Replicas | 1 | 1 |
| Resource limits | 14Gi memory | 14Gi memory |

### Intentional Differences

#### MCP_FILE_TTL_HOURS

- **QA**: Set to `24` to exercise the TTL expiry code path during testing.
- **Prod**: Left unset (commented out) because:
  - Expiring handles breaks long-running workflows that still hold a `file_uuid`
  - The main benefit is bounding `registry.db` growth (rows are tiny)
  - Expiry now also asks the cloud to delete the object, but only when
    credentials are present and only best-effort; use `cleanup_expired`
    (`dry_run=false`) for an explicit sweep. `MCP_FILE_TTL_HOURS` is still not a
    storage-cost control.

See [environment-variables.md](environment-variables.md#mcp_file_ttl_hours) for details.

### Identical Configuration

The following must be **identical** across environments (enforced by CI tests):

| Setting | Value | Notes |
|---------|-------|-------|
| `MCP_TRANSPORT` | `streamable-http` | Transport protocol |
| `MCP_PATH` | `/cells/mcp` | MCP endpoint path |
| `MCP_STATE_DIR` | `C:\state` | Registry database location |
| Health probe paths | `/cells/mcp/health` | Readiness/liveness probes |
| Secret key names | `ASPOSE_CLOUD_CLIENT_ID`, `ASPOSE_CLOUD_CLIENT_SECRET` | Credential references (`secretKeyRef`) |

### Optional hardening

Both manifests keep `MCP_AUTH_MODE=off` so cluster-internal clients work
unchanged. Before exposing the service outside the cluster, or on a shared
namespace, add:

```yaml
- name: MCP_AUTH_MODE
  value: apikey
- name: MCP_API_KEY_HASHES
  valueFrom:
    secretKeyRef:
      name: cells-cloud-mcp-credentials
      key: MCP_API_KEY_HASHES       # SHA-256 hex digests, comma-separated
- name: MCP_RATE_LIMIT_PER_MINUTE
  value: "120"
- name: MCP_DAILY_CALL_LIMIT
  value: "10000"
- name: MCP_DAILY_BYTES_LIMIT
  value: "10737418240"
```

Never put raw API keys in the manifest. Generate hashes with
`printf '%s' "$KEY" | sha256sum`. Readiness fails closed in `apikey` mode when
no hash is configured.

### Running more than one replica

The SQLite registry is local. Keep `replicas: 1` unless you either place
`registry.db` on a shared `ReadWriteMany` volume or enable portable signed
handles:

```yaml
- name: MCP_SIGNED_HANDLES
  value: "1"
- name: MCP_HANDLE_SECRET
  valueFrom:
    secretKeyRef:
      name: cells-cloud-mcp-credentials
      key: MCP_HANDLE_SECRET
```

Every replica must share `MCP_HANDLE_SECRET` and `MCP_DOWNLOAD_SECRET`. With
signed handles, a handle issued by one replica resolves on another even though
its local registry has no row; `list_files`, expiry cleanup and local GC remain
per-replica. Keep `maxSurge: 0` unless the registry is shared, because a surge
pod's `list_files` view would otherwise be disjoint.

## Deployment Manifests Structure

```
configuration/
├── prod/
│   ├── cells-cloud-mcp-deployment.yaml   # Deployment spec
│   ├── cells-cloud-mcp-service.yaml      # Service (port 8080)
│   └── cells-cloud-mcp-ingress.yaml      # Ingress routing
└── qa/
    ├── cells-cloud-mcp-deployment.yaml
    ├── cells-cloud-mcp-service.yaml
    └── cells-cloud-mcp-ingress.yaml
```

## State Persistence

### Registry Database

The server stores file handle mappings in `registry.db` (SQLite) at `MCP_STATE_DIR`.

| Deployment | Volume Type | Behavior |
|------------|-------------|----------|
| Current (both envs) | `emptyDir` | Lost when pod is recreated |
| Recommended (prod) | `PersistentVolumeClaim` | Survives pod recreation |

### emptyDir Limitations

With `emptyDir` (current default):
- **Pod restart** (`kubectl rollout restart`): Data **preserved**
- **Pod reschedule** (node failure, eviction): Data **lost**
- **Deployment update**: Data **lost**

When data is lost:
- Bare-uuid handles become invalid ("Unknown or expired file uuid")
- With `MCP_SIGNED_HANDLES=1`, signed handles still resolve on a fresh pod as
  long as the signing secret is unchanged; only `list_files`/expiry metadata is
  lost
- Cloud files remain in Aspose Storage; without the signed secret they are
  unreachable via handles
- Workflows holding bare uuids will fail

### Migrating to PersistentVolume (Production)

For production durability, replace `emptyDir` with a PVC:

```yaml
# In deployment.yaml
volumes:
  - name: mcp-state
    persistentVolumeClaim:
      claimName: cells-cloud-mcp-state

# Create PVC separately
apiVersion: v1
kind: PersistentVolumeClaim
metadata:
  name: cells-cloud-mcp-state
  namespace: cells
spec:
  accessModes:
    - ReadWriteOnce
  resources:
    requests:
      storage: 1Gi
  storageClassName: <your-storage-class>
```

> **Note**: With `ReadWriteOnce`, only one pod can mount the volume.
> The server uses SQLite which does not support concurrent writers,
> so `replicas` must stay at 1 unless portable signed handles are enabled
> (resolution only; listing/cleanup remain per-replica).

## Health Checks

The server exposes these HTTP endpoints for monitoring:

| Endpoint | Purpose | Response |
|----------|---------|----------|
| `GET /cells/mcp/health` | Liveness probe | `{"status": "ok"}` |
| `GET /cells/mcp/ready` | Readiness probe; also validates auth and signed-handle configuration | `{"status": "ok"}` or `503` |
| `GET /cells/mcp/metrics` | Prometheus text exposition | `text/plain` |
| `GET /cells/mcp/version` | Version info | `{"version": "26.11.1"}` |
| `GET /cells/mcp/client` | Browser client UI | HTML page |

### Probe Configuration

```yaml
readinessProbe:
  httpGet:
    path: /cells/mcp/health
    port: http
  initialDelaySeconds: 5
  periodSeconds: 10

livenessProbe:
  httpGet:
    path: /cells/mcp/health
    port: http
  initialDelaySeconds: 15
  periodSeconds: 20
```

## Troubleshooting

### Pod stuck in CrashLoopBackOff

1. Check health probe configuration:
   ```bash
   kubectl -n cells describe deployment cells-cloud-mcp-server
   ```
2. Verify probe path matches the server route (`/cells/mcp/health`)
3. Check logs: `kubectl -n cells logs <pod-name>`

### "Unknown or expired file uuid" errors

This indicates the registry database was lost:
- Check if pod was rescheduled: `kubectl -n cells get events`
- Consider migrating to PVC for production (see above)

### Credentials not working

1. Verify Secret exists and has correct keys:
   ```bash
   kubectl -n cells get secret cells-cloud-mcp-credentials -o jsonpath='{.data}'
   ```
2. Check pod environment:
   ```bash
   kubectl -n cells exec <pod-name> -- env | grep ASPOSE
   ```
3. Verify credentials on [Aspose Cloud Dashboard](https://dashboard.aspose.cloud/)

## CI/CD Integration

The GitLab CI pipeline (`.gitlab-ci.yml`) includes configuration consistency checks:

```bash
# Run locally
python -m pytest tests/test_manifests.py -v
```

These tests verify:
- Credentials use Secret references (not inline values)
- Probe paths are consistent between environments
- Secret key names match across environments
- Transport configuration is synchronized

## See Also

- [Environment Variables Reference](environment-variables.md)
- [Building Docker Images](how-to-build-docker-images.txt)
- [Main README](../README.md)
