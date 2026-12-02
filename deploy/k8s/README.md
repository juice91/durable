# Kubernetes manifests

`kustomization.yaml` renders one instance of the platform into the namespace `pydanticos`: Postgres, PgBouncer, the
worker, the API, Studio, the observability stack, the backup job and the network policies. `deploy/scripts/up.sh` renders
and applies it. Everything the scripts need is in this directory and `deploy/scripts`.

## A second instance in another namespace

One cluster can run more than one instance, each in its own namespace (a staging copy, the public export beside a
private deployment). The namespace is a parameter of the scripts, not something to edit in a manifest:

```sh
# The default instance: nothing changes.
deploy/scripts/up.sh --secrets-env secrets.env

# A second one, in the namespace `staging`.
export PYDANTICOS_BACKUP_DIR=~/pydanticos-data/backups-staging     # its own folder, required
deploy/scripts/up.sh --namespace staging --secrets-env staging-secrets.env
```

`--namespace NAME` (or `PYDANTICOS_NAMESPACE=NAME`) is accepted by `up.sh`, `down.sh`, `status.sh`, `destroy.sh`,
`tunnel.sh` and `k3s-secrets-encryption.sh`; `restore.sh`, `workers.sh` and `local-admin.sh` read the variable. A name
is a lowercase DNS label of at most 30 characters; `iam`, `default`, `external-secrets`, `toolhive-system`, `kube-*`
and `mcp-*` are refused. With the default (`pydanticos`) the rendered manifests are what they have always been, byte for
byte, so an existing deploy does not roll.

### What a second instance gets of its own

| What | How it differs |
|---|---|
| The namespace and everything in it | Postgres and its volume, PgBouncer, API, worker, Studio, observability, backup job, network policies, the Secret `pydanticos-secrets` and the ConfigMap `pydanticos-config` (namespaced, so the names stay) |
| In-cluster addresses | `postgres.<namespace>.svc.cluster.local` and `pgbouncer.<namespace>.svc.cluster.local:6432` follow the namespace; Studio's API rewrite target is `http://api:8000`, which the pod's resolver completes to its own namespace, so the Studio image is the same for every instance |
| MCP cluster-scoped objects | ClusterRoles, the ClusterRoleBinding and the ValidatingAdmissionPolicy and its binding become `<namespace>-mcp-tenant*`, so two instances never overwrite each other's |
| MCP tenant namespaces | `mcp-<namespace>-tenant-<hash>` instead of `mcp-tenant-<hash>`: the same tenant id in two instances does not share a namespace. The platform reads its instance from `EAP_MCP_PLATFORM_NAMESPACE`, which `up.sh` sets in the ConfigMap. The default instance keeps `mcp-tenant-*`, so its existing tenant namespaces stay valid |
| Backups | A folder of its own, `PYDANTICOS_BACKUP_DIR` (required: each instance's job prunes its own dumps, and two in one folder would prune each other's). A folder under the data directory needs no new mount |
| Attachments | Object storage is keyed by tenant: give the instance its own bucket, `PYDANTICOS_BLOB_S3_BUCKET=<bucket>` (it replaces `EAP_BLOB_S3_BUCKET` in the rendered ConfigMap), and its own credentials in its secrets file |
| Secrets | Its own secrets file (`--secrets-env`); never the first instance's |

### What is shared

- The cluster itself (the Colima profile and its k3s): CPU, memory and disk are one pool. Size it for both.
- The ToolHive operator (`deploy/scripts/toolhive.sh`), installed once per cluster: it serves the MCP tenant namespaces
  of every instance.
- The built images: `up.sh` builds `pydanticos-python:<git sha>` and the Studio image in the cluster's Docker, and the
  same names serve every namespace.
- The host data directory (`PYDANTICOS_DATA_DIR`) and the model gateway on the host (`EAP_LITELLM_BASE_URL`).

### Identity services and external secrets stay with the default instance

The identity namespace `iam` (ZITADEL and OpenFGA) is installed once, by the default instance. Their network policies admit
that instance's namespace only, and their databases live in its Postgres. A second instance therefore runs without them:

- Sign in with the built-in local admin (`EAP_AUTH_MODE` and the `EAP_LOCAL_ADMIN_*` fields, see `docs/admin-account.md`)
  or leave access open on a private network (`openaccess`).
- `up.sh --namespace` refuses ZITADEL and OpenFGA fields in the secrets file, never deploys or scales anything in `iam`
  and never creates its Secrets.
- Using the shared ZITADEL from a second instance means adding that namespace to the `iam` network policies and
  an organization per instance; the scripts do not do that for you.

### Reaching it: the port-forward ports

`tunnel.sh` forwards three ports, the same number on both ends. The default instance uses 13000 (Studio), 18000 (API) and
13002 (Grafana). Another instance must choose its own, or the second tunnel fails with "address already in use":

```sh
export PYDANTICOS_STUDIO_PORT=23000 PYDANTICOS_API_PORT=28000 PYDANTICOS_GRAFANA_PORT=23002
deploy/scripts/up.sh --namespace staging --secrets-env staging-secrets.env     # the same values: see below
deploy/scripts/tunnel.sh HOST --namespace staging
```

Run `up.sh` with the same two variables: the rendered ConfigMap carries the CORS origins of the loopback Studio page and
Studio its loopback API URL, and both follow `PYDANTICOS_STUDIO_PORT` and `PYDANTICOS_API_PORT`. `tunnel.sh` stops only
the stale forwards of its own namespace.

### Removing one

```sh
deploy/scripts/destroy.sh --namespace staging
```

deletes that instance's namespace, its MCP tenant namespaces and its cluster-scoped names, and nothing else: not the
default instance, not `iam`, not the Colima profile. The backup folder is left in place.
