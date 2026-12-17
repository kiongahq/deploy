# Architecture

This document describes how the deploy repository is organized and how it puts the
Kionga components together.

## Bird's-eye view

The component repositories each build one or more images. This repository holds
no application code; it decides how those images run. There are three targets:

| Target | Entry point | Images |
| --- | --- | --- |
| Local stack | `make local-up` (`compose.yaml`) | Built from sibling checkouts in `KIONGA_SRC` |
| Single server | `make public-up` (`vm/up.py`, `vm/compose.yaml`) | Released `ghcr.io/kiongahq/*` images pinned by digest |
| Kubernetes | `helm/kionga`, `scripts/deploy-kubernetes.sh` | Released images; kind builds from checkouts |

The local stack runs PostgreSQL (pgvector), Kafka with a Kafka REST proxy, Redis,
RustFS object storage, MLflow, Prefect, Langfuse, Dex with a GLAuth test directory,
and the Kionga services: `gateway`, `feature-gateway`, `storage-proxy`,
`serving-manager`, `trace-proxy`, `pipeline-runner`, `agent-runtime`,
`feature-materializer`, `realtime-processor` and `jupyter`, plus the optional `ide`
and log exporter profiles.

## Code map

### Compose

- `compose.yaml`: the local stack. Build contexts point at `${KIONGA_SRC:-..}/<repo>`.
- `compose.public.yaml`, `caddy/Caddyfile`: TLS edge (Caddy) and OIDC login for
  a public server built from the local stack (`public-up.sh`).
- `sso/`: Dex configuration (`dex.yaml`), the GLAuth test directory (`glauth.cfg`)
  and the login-page provider template (`providers.tmpl`).
- `mlflow/Dockerfile`: the MLflow server image, which doubles as the model server
  image (`kionga-mlflow`). `postgres/init.sql` and `objectstore-init.py` bootstrap
  databases and buckets. `objectstore-init.py` also creates the read-only user the
  serving manager downloads artifacts with, and fails if that user can write, and
  the gateway's blog media user (put, get and delete under `media/` in
  `kionga-blog-media`), and fails if that user can reach anything else.
- `.env.example`: every setting operators put in `.env`.

### `vm/`

`up.py` deploys `vm/compose.yaml` (gateway and Caddy) from a non-secret deployment
JSON (`deployment.example.json`), a config file (`config.example.json`) and secret
files in `secrets_directory`. With `"secrets": {"provider": "openbao"}` (set in
`deployment.example.json` for new installs; an omitted block keeps operator-delivered
files) the bundled OpenBao writes those files:
`compose.openbao.yaml` adds one OpenBao server and an OpenBao Agent, `up.py` starts
them before the platform, removes the previous files, waits for the Agent to
render every one, and then runs the same file checks it runs on files an operator
delivers (`"secrets": {"provider": "files"}`). It never recreates OpenBao, which
would seal it. Two optional overlays add agent teams when
`deployment.json` enables them: `compose.teams.yaml` (designer runner and trace
proxy) and `compose.sandbox.yaml` (sandbox manager). Both use internal networks, and
Caddy stays the only public listener.

### `helm/`

`helm/kionga` is the chart (`kubeVersion >= 1.29`): workloads, config, RBAC,
network policies, edge and monitoring templates, Kionga's CRDs
(`templates/crds.yaml` renders `files/crds`, a link to `config/crd`), applications
and functions (`templates/applications.yaml`: wildcard certificate, fallback
Ingress, build egress, NetworkPolicies), the cluster preflight
(`templates/preflight.yaml`) and opt-in managed operations access
(`templates/operations-access.yaml`) and the OpenBao SecretStore
(`templates/secret-store.yaml`). `helm/prerequisites` installs cert-manager, KEDA,
the KEDA HTTP add-on, KServe, OpenBao (three Raft servers, TLS from cert-manager),
External Secrets Operator and Reloader at pinned versions. `production.example.yaml`
(platform Secrets from OpenBao), `providers/` (EKS, GKE, AKS and storage classes),
`secretstore-openbao.example.yaml`, the optional cloud stores
`secretstore-{aws,gcp,azure}.example.yaml` and `externalsecret-workload.example.yaml`
are starting points for real clusters.

### `config/`

Plain manifests: CRDs (`crd/`), operator and integration-worker deployments
(`deploy/`), RBAC, default-deny and allow network policies, optional Istio strict
mTLS, PostgreSQL backups and Dex settings.

### `kind/`, `scripts/`

- `workspace.sh`: clone or fast-forward every component (`make workspace`).
- `local-up.sh` with `build_inputs.py`: rebuild only images whose inputs changed
  (Dockerfile, build arguments and copied files, across repositories), retry
  pulls, move busy host ports, and start the stack.
- `demo-smoke.sh`, `stress-test.sh`, `tests/load/gateway.js`: smoke, concurrency
  and k6 load tests.
- `bootstrap-k8s-tools.sh`, `kind-up.sh`, `e2e-kind.sh`, `deploy-kubernetes.sh`,
  `cloud-preflight.py`, `verify-production.py`: the Kubernetes path.
- `openbao-bootstrap.sh`: initialize, unseal and configure OpenBao (KV v2, the
  credential transit key, Kubernetes auth and one policy per consumer) and seed
  platform secrets. Idempotent; key shares stay with the operator. `--compose`
  targets the bundled server of a Compose or single-server install through
  `compose exec`; there `approle` gives the OpenBao Agent a read-only role and
  its two login files, and `tls` makes the private CA and server certificate.
- `openbao_agent.py`: the table of secrets the Compose `secrets` profile takes
  from OpenBao, and the writer of the Agent configuration (`vm/up.py` uses it
  too). `config/openbao/` holds the server configuration, its entrypoint and
  the Agent's health check.
- `compose-secrets-smoke.sh`: the live Compose `secrets` lane (`compose-secrets`
  in `.github/workflows/ci.yml`), built on the functions of `local-up.sh`.
- `kind-ci-up.sh`, `e2e-runtime.py` and `kind/ci/`: the live-cluster lane
  (`.github/workflows/kubernetes-e2e.yml`). `support-bundle.py`: redacted
  diagnostics from a Kubernetes install.
- `migrate-minio-to-rustfs.sh` with `migrate_objects.py`: copy an older MinIO
  volume into RustFS, verified per object.

### `tests/`

Gate tests: local bootstrap, port fallback, network exposure, restart policy, SSO
wiring, the MLflow server, object migration and the production deploy path.

## Invariants

- **Loopback by default.** The local stack publishes ports on
  `KIONGA_BIND_ADDRESS` (default `127.0.0.1`), because it uses development
  credentials.
- **Production never builds from source.** `vm/compose.yaml` and the chart use
  released images by digest; `vm/compose.yaml` is never merged with
  `compose.yaml`.
- **Secrets stay out of Git and out of plain config.** They arrive as environment
  variables or `*_FILE` files. On Kubernetes they come from OpenBao through External
  Secrets Operator by default; on a single server and with the Compose `secrets`
  profile an OpenBao Agent renders them as files. Every component is open source
  (no HashiCorp Vault).
- **One source per secret.** A secret OpenBao owns is refused in `.env` and the
  shell (`public-preflight.sh`, `local-up.sh`), and the variable that carried it is
  emptied in `compose.secrets.yaml`. A secret moves to OpenBao only when every
  service that reads it can read a file.
- **OpenBao is never in dev mode and never published.** Raft storage on a named
  volume, TLS from a private CA, no host port, an internal network shared only
  with its Agent. It starts sealed; nothing unseals it without the operator's keys
  (the local stack keeps them in `.local-state` for convenience).
- **One ML version set.** MLflow and scikit-learn in `mlflow/Dockerfile` match the
  pipeline runner and the Jupyter image.
- **The stack resumes whole** after Docker or the host restarts
  (`restart: unless-stopped`).
- **The Docker socket is a trust boundary.** Only `serving-manager`,
  `pipeline-runner` and `sandbox-manager` mount it.
- **Sandboxes fail closed.** `sandbox-manager` runs with `runsc` or creates nothing.
  The unsafe runtime flag is a local development opt-in. `compose.public.yaml`
  pins it off, `scripts/public-preflight.sh` rejects it, and `vm/` and the chart have
  no setting for it (`tests/test_sandbox_manager.py`, `tests/test_vm_agent_teams.py`).

## How it connects to other components

CI and `make workspace` clone platform, serving, trace-proxy, agent-runtime,
pipeline-runner, sdk-python, workspace, contracts and docs at `main`, so a change
in any of them that breaks how the pieces fit fails here. The list of repositories
lives in `scripts/workspace.sh`; the organization's full list is `repos.txt` in
[kiongahq/.github](https://github.com/kiongahq/.github).

## Cross-cutting concerns

- **Testing.** Gate tests on every push; the Pressure workflow boots the real stack
  nightly. See [CONTRIBUTING.md](CONTRIBUTING.md).
- **Documentation.** Operator-facing behavior is documented in the product
  documentation under Deploy and operate; keep it in step with this repository.

## Running pipeline Jobs on Kubernetes

Compose is a trusted, single-operator environment. Pipeline and serving
managers hold the engine socket and internal services share credentials.
Restricting published ports does not isolate mutually untrusted code.

The chart gives control components separate ServiceAccounts. Only the
gateway, operator and integration worker among the six core Deployments
automount API credentials. The gateway, feature gateway and storage proxy
still consume the shared internal token. A ServiceAccount per component
does not give each request, project or Job its own identity.

Before enabling `pipelineExecutor.kubernetes` or upgrading an enabled install:

1. Pre-create a dedicated namespace. Keep Secrets, privileged ServiceAccounts
   and other workloads out. The gateway can create Jobs there, which can
   confer indirect access to namespace credentials even without Secret RBAC.
   Set a ResourceQuota and the label
   `pod-security.kubernetes.io/enforce=restricted`. Live Helm preflight checks
   the namespace and label. Offline rendering only validates its name.
2. Use a CNI that enforces NetworkPolicy. With `networkPolicy.enabled` the
   chart selects Pods labelled `app.kubernetes.io/managed-by=kionga` in
   that namespace and allows no ingress or egress by default. Before upgrading,
   add separate allow policies for necessary peers and ports, including DNS
   if needed. Audit all existing policies because their allowances add up.
   With chart policies disabled, supply the entire boundary yourself.
3. Verify a Job can run offline, cannot reach another project's Pod or
   the Kubernetes API, and can reach only approved dependencies. Check
   effective gateway permissions, including grants outside the chart.
   This Role grants create/get/delete for Jobs and list for Pods and Events.
   The executor disables automatic ServiceAccount token mounting on Jobs.

All projects share this namespace. Project labels support policy selection.
They do not authenticate callers. For mutually untrusted tenants, provide
separate trust domains, enforce image and admission policy, and assess
runtime isolation before admitting workloads.

## PostgreSQL restore evidence

For a local drill, put PostgreSQL server tools including `pg_config` on PATH
and set `KIONGA_SRC` to the parent of a platform checkout. Run as an ordinary
user.

```sh
KIONGA_REQUIRE_POSTGRES_DRILL=1 python3 -m pytest -q tests/test_postgres_recovery.py
```

The test initializes a temporary server on a private Unix socket, loads the
initial platform migration and writes two synthetic tenants with the same
resource ID. It runs `pg_dump -Fc`, restores into a fresh database, and tests
the result as a role without superuser or row security bypass. It also
proves that the check fails on the source or with extra read or write access.
No running database or backup credentials are needed.

The isolated Kind release rehearsal runs the same probes against the
gateway's migrated schema, alongside the 128-row comparison and object
digest check. The summary records elapsed dump, restore and probe time.
Use separate staging restores of your own backups to measure actual
recovery time and data loss. Include the credential key or OpenBao snapshot
and unseal material, artifact versions, workspace volumes and engine state.
Verify identity, restored encrypted credentials and job reconciliation.
This drill verifies PostgreSQL tenant filtering under the supplied tenant
setting. It does not authenticate that setting or prove point-in-time
recovery, storage recovery or production access controls.
