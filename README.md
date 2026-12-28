# deploy

[![CI](https://github.com/kiongahq/deploy/actions/workflows/ci.yml/badge.svg)](https://github.com/kiongahq/deploy/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/license-MIT-blue.svg)](LICENCE)

Run Kionga: on your machine with Docker Compose, on a single server, or on Kubernetes.

## Background

Kionga is a self-hosted platform for machine learning, data and AI agents, built
from several component repositories. This repository runs them together:

- a local stack (`compose.yaml`) that builds every image from sibling checkouts,
- a single-server install (`vm/`) from released images pinned by digest,
- a Helm chart (`helm/kionga`) with production values and EKS, GKE and AKS
  overlays, plus a kind cluster for local Kubernetes testing.

## Install

You need Git, Docker with Compose, and GNU Make.

```bash
mkdir kionga && cd kionga
git clone git@github.com:kiongahq/deploy.git
make -C deploy workspace      # clones the component repositories beside deploy
```

## Usage

```bash
cd deploy
make local-up                 # start; pulls and builds only what is missing
make local-build-up           # also rebuild images whose sources changed
make local-start              # cached images only: no downloads or builds
```

`make local-up` heals the usual local snags on its own:

- **Engine:** if the Podman machine is up but not answering (for example after
  its port forwarder was killed), it restarts the machine; containers and volumes
  are kept. On macOS it starts Docker Desktop when it is closed.
- **Ports:** a busy port from a default or `.env` moves to a free one, and the
  choice is remembered in `.local-state/ports.env` so URLs stay stable. Only a
  port set in the shell for that command (`POSTGRES_PORT=… make local-up`) is
  left as given.
- **Workspace tokens:** `JUPYTER_TOKEN`, `IDE_PASSWORD`,
  `KIONGA_WORKSPACE_JOB_TOKEN` and `KIONGA_SANDBOX_TOKEN` are random, generated once and kept in
  `.local-state/secrets.env` (mode 0600, ignored by Git) so restarts keep working.
  A value in the shell or in `.env` wins, and must be at least 32 characters.
  To rotate them, delete the file and run `make local-up` again.
- **Trace proxy keys:** the same file holds a random `TRACE_PROXY_PROJECT_KEY`, which
  agents use to call the trace proxy, and `TRACE_PROXY_KEYS`, the proxy's list holding
  only that key's SHA-256. For real OpenAI-compatible models, put the provider key in
  `LLM_UPSTREAM_API_KEY` in `.env`, not `OPENAI_API_KEY`: the proxy holds it and agents
  never see it. `make public-up` and other deployments never read this file; set both
  values yourself (`.env.example` has the commands).
- **Model artifact reader:** the file also holds `SERVING_OBJECTSTORE_ACCESS_KEY` and
  `SERVING_OBJECTSTORE_SECRET_KEY`. `objectstore-init` creates that user with read-only
  access to `kionga-models` and `kionga-artifacts`, and the serving manager downloads
  artifacts with it instead of the store's root user.
- **Blog media user:** the file also holds `BLOG_MEDIA_OBJECTSTORE_ACCESS_KEY` and
  `BLOG_MEDIA_OBJECTSTORE_SECRET_KEY`. `objectstore-init` creates that user with put,
  get and delete on `media/` in `kionga-blog-media` and nothing else, and proves it
  on every start. The gateway keeps blog images with it; it never holds the store's
  root keys. A checkout from before this user existed gets one on its next
  `make local-up`, and a `.env` used with `public-up.sh` gets both added once. Other
  deployments set both in `.env` (`.env.example` has the command); the access key
  must differ from the root user's and the reader's.
- **Disk:** builds count the host's free space plus space the Podman machine
  already holds but does not use. If that is short, it removes dangling
  (untagged, unused) images; tagged images, containers and volumes are never
  touched. Set `KIONGA_AUTO_PRUNE=0` or `KIONGA_AUTO_RECOVER_ENGINE=0` to opt out.

Open the console URL printed by startup (normally [http://127.0.0.1:8080](http://127.0.0.1:8080))
and sign in with `admin` / `kionga-local`. The numeric address matches the container
binding and readiness check. Single sign-on also requires the configured callback
host (normally `localhost`) to reach this same gateway. Stop a standalone
`make run` gateway on the same port before using the Compose stack. Other
targets: `make local-status`, `make local-logs`, `make local-down`, `make ide-up`
(browser IDE), `make workspace-pull` (update clean checkouts) and `make smoke`
(end-to-end check against the running stack).

### Verify the first model on Compose

Use a dedicated, freshly started local Compose stack with curl, Python 3.11
and a local administrator who can see all projects. A standalone gateway
can display sample runs without a runner, logs, an artifact or a server.
Start with the checks that sign in and read status without submitting work.

```bash
make preflight
```

The checks use the local sign-in above. Export `KIONGA_LOCAL_USERNAME` and
`KIONGA_LOCAL_PASSWORD` for another local account or `KIONGA_TOKEN` for an API
key with equivalent access. Never send credentials to an untrusted gateway.
The script reads numeric port settings from the shell, then
`.local-state/ports.env`, then `.env`. Use `GATEWAY` to override the gateway URL.
It checks storage through that gateway and contacts the other services on
127.0.0.1 without credentials.

| Failure | Where to look |
| --- | --- |
| Gateway or sign-in | Check the URL printed by startup and `GATEWAY_PORT`. A different process may own port 8080. |
| Storage or missing kionga-models | Check `make local-status`, objectstore-init, objectstore and storage-proxy. In Compose the gateway uses `http://storage-proxy:8084`. A refusal at localhost:8084 alone cannot identify the cause. |
| Prefect, MLflow or serving manager | Confirm the published `PREFECT_PORT`, `MLFLOW_PORT` and `SERVING_MANAGER_PORT`. Check `make local-logs` locally for readiness and credentials. |

**Run the next command only on an isolated test stack.** It creates a project,
run and registered model, then starts a model server and leaves them available.
Compose shares one endpoint per model name across projects. The check refuses
an existing visible churn-classifier endpoint. It cannot detect hidden projects,
orphaned containers or concurrent deploys. Do not run it on a shared engine.

```bash
make first-model
```

A pass prints the new run ID, Prefect ID, four completed steps, model ID,
version, accuracy, training and registration log checks, endpoint host and one
binary prediction through the gateway. Open that run's **train-model** and
**register-model** logs. A successful status alone cannot pass. Use a
pipeline-runner checkout with training output and the registered model ID in
its logs. After updating the checkout use `make local-build-up` to rebuild
changed images. This check targets the built-in Compose training flow only.

`make smoke` includes the same path before its agent and feature checks. For
older images it accepts a scoped training success event with an explicit warning
if the runner emitted no logs. Use `REQUIRE_RUNNER_LOGS=1 make smoke` for the
same strict checks as `make first-model`. To test a particular runner revision
in an isolated CI stack, run the Pressure workflow with `pipeline_runner_sha`
set to its 40-character commit ID. This also enables strict checks. For a
coordinated MLflow update, set `workspace_sha` to the corresponding workbench
commit ID. Pressure checks that the tracking and serving image, training runner
and workbench agree on MLflow before building.

### Network exposure

The local stack ships development credentials, so every port it publishes binds to
`KIONGA_BIND_ADDRESS`, which defaults to `127.0.0.1`. Nothing is reachable from
other machines until you widen it:

| Setting | Effect |
| --- | --- |
| unset (default) | Every published port, including Postgres `5432`, Redis `6379` and Kafka `9092`, listens on `127.0.0.1` only |
| `KIONGA_BIND_ADDRESS=0.0.0.0` | The console, APIs and data services listen on every interface; use only on a trusted network after changing the default credentials |
| any value | Jupyter (`8888`), the log exporter and its search backends stay on `127.0.0.1` |

`compose.public.yaml` removes every host port except Caddy's `80` and `443`
(`tests/test_network_exposure.py`, `tests/test_sso.py`).
It also refuses to start with any built-in local credential: the
`public-preflight` service (and `public-up.sh`) runs `scripts/public-preflight.sh`,
which fails when a credential listed in `.env.example` is unset or equals a local
default, and the services that hold those credentials wait for it to succeed.

Langflow is an optional agent canvas. Start it with `make langflow-up` and stop
it with `make langflow-down`, using the same Docker or Podman engine as the
rest of Kionga. Open **Agents → Langflow** in the console. The `langflow-data`
volume keeps local flows across restarts.

### PostgreSQL credentials

Local startup generates a random PostgreSQL password and stores it in the ignored
`.local-state/secrets.env` file with owner-only permissions. Compose requires this
credential; it has no built-in PostgreSQL password fallback.

For an existing local database that used the former default, keep its volume and
start the existing PostgreSQL container, then run:

```bash
python3 scripts/rotate-local-postgres.py
```

The command rotates the database role, updates the private local configuration,
and recreates currently running database consumers. It briefly interrupts those
services but retains the database volume. Use `--container NAME` for a differently
named local PostgreSQL container. Do not delete the data volume to change a password.

Public deployments must use their own credentials. If a public database used the
former default, rotate that role and update all of its clients through the deployment's
secret-management process. Removing a default from Git does not revoke a password.

### Secrets from OpenBao (Compose and single server)

[OpenBao](https://openbao.org) (MPL-2.0) is bundled with every way to run Kionga.
On Compose and on a single server it is one server on Raft storage with TLS from a
private CA, never dev mode, with no published port. An OpenBao Agent logs in with
AppRole (a `role-id` and a `secret-id` file, mode 600; Compose has no workload
identity to log in with), reads only the KV paths it renders, and writes each
secret to a file. Services read `<NAME>_FILE`.

**Single server (`public-up.sh`, `vm/up.py`).** New installs use OpenBao:
`vm/deployment.example.json` sets `"secrets": {"provider": "openbao"}`. The Agent
runs as the user that runs `vm/up.py`, in group 65532 (the platform containers'
group), with no capabilities. It writes every secret file into
`secrets_directory` (owner that user, group 65532, mode 0640), and the
installer's file checks decide whether the platform starts, as they do for files
you deliver yourself. Run `openbao-bootstrap.sh` as that same user: `vm/up.py`
refuses AppRole files another user owns, because the Agent could not read them.
First start:

```bash
bash public-up.sh /etc/kionga/deployment.json   # starts OpenBao, then stops and prints the next two commands
scripts/openbao-bootstrap.sh all --compose kionga-public --key-file KEYS \
  --approle-dir /etc/kionga/openbao/approle --agent-path gateway --agent-path shared
scripts/openbao-bootstrap.sh seed --compose kionga-public --key-file KEYS --from-dir DIR \
  --generate shared/KIONGA_INTERNAL_TOKEN=hex:24 --generate gateway/KIONGA_CREDENTIAL_KEY=base64:32
bash public-up.sh /etc/kionga/deployment.json
```

`KEYS` is a private file that receives the unseal keys and the root token; keep it
off the server. `DIR` holds the values you choose, one file per secret at
`DIR/<path>/<NAME>`: `gateway/DATABASE_URL`, `gateway/OIDC_CLIENT_SECRET`. Agent
teams add `agent-designer/KIONGA_DESIGNER_RUNNER_TOKEN` and
`tracing/{TRACE_PROXY_PROJECT_KEY,TRACE_PROXY_KEYS,LLM_UPSTREAM_API_KEY}`, sandboxes
`sandbox/KIONGA_SANDBOX_TOKEN`, and each name in `secret_references.files` lives at
`secret-references/<NAME>`. The message `public-up.sh` prints lists the exact paths
for your deployment file. `python3 vm/up.py deployment.json --secrets-only` renders
and checks the files without starting the platform.

*Upgrading.* A deployment file with no `secrets` block (one written before OpenBao
was bundled) keeps delivering its own files, exactly as before; nothing about
OpenBao starts. To move it to OpenBao, add `"secrets": {"provider": "openbao"}`,
run the bootstrap above, and seed the values your files hold today.

**Compose (`compose.yaml`).** `make local-up SECRETS=openbao` turns on the
`secrets` profile and `compose.secrets.yaml`; the choice is remembered in
`.local-state/secrets-mode` (`SECRETS=local` goes back). It initializes, unseals
and seeds OpenBao by itself and keeps the unseal keys in `.local-state/openbao`,
which is right for a laptop only. Each reader's files live on its own tmpfs
volume, owned by root with the reader's group (setgid), mode 0440, so no other
user in that container can read them. OpenBao then owns the gateway's sign-in client
secret, break-glass password and credential key, the sandbox token and the Agent
Designer runner token (`python3 scripts/openbao_agent.py names`). A value for one
of them in `.env` or the shell stops the start: each secret has one source. The
other credentials (PostgreSQL, the object store, the internal token, workspace
tokens, Langfuse) stay where they were, because at least one service that needs
each can only read it from its environment. The legacy public overlay
(`KIONGA_LEGACY_PUBLIC_DEPLOY=1 ./public-up.sh`) uses the same profile with
`KIONGA_SECRETS=openbao`, which `.env.example` sets for new installs, and prints the
bootstrap commands; `KIONGA_SECRETS=env`, or a `.env` without the line, keeps every
secret in `.env`.

**Day two.**

- *Unseal.* OpenBao starts sealed after every restart of its container or the
  host, and services that read its files wait. Run
  `scripts/openbao-bootstrap.sh unseal --compose kionga-public --key-file KEYS`
  (`--compose kionga` for `compose.yaml`), then `public-up.sh` again on a single
  server.
- *Rotate a secret.* `scripts/openbao-bootstrap.sh seed --compose PROJECT --key-file KEYS --rotate gateway/KIONGA_LOCAL_PASSWORD=hex:24`
  (or `--from-dir DIR --overwrite`). The Agent rewrites the file within a minute
  (`KIONGA_OPENBAO_RENDER_SECONDS`, or `secrets.openbao.render_interval_seconds`).
  Services read secrets at start: recreate the reader
  (`bash scripts/container.sh compose -f compose.yaml up -d --force-recreate gateway`, which
  adds the `secrets` overlay for you), or run `public-up.sh` again on a single server.
  Never rotate `gateway/KIONGA_CREDENTIAL_KEY` this way: it encrypts stored account
  credentials, which would no longer open with a new key.
- *Rotate the Agent's login.* `scripts/openbao-bootstrap.sh approle --compose PROJECT --key-file KEYS --approle-dir DIR --agent-path ... --rotate-secret-id`,
  then restart `openbao-agent`.
- *Back up.* `scripts/openbao-bootstrap.sh snapshot --compose PROJECT --key-file KEYS --snapshot-file /backups/openbao-2026-11-29.snap`
  streams a Raft snapshot from the server to that host path through
  `compose exec`, so its size is not limited by the container's 16 MiB `/tmp`.
  The file is created mode 600 and an existing file is never overwritten. It is
  encrypted with OpenBao's own keys: keep it off the server, with the key
  shares that unseal it.
- *Restore.* `scripts/openbao-bootstrap.sh restore --compose PROJECT --key-file KEYS --snapshot-file FILE --confirm-restore`
  replaces everything OpenBao holds (secrets, policies, AppRole, the transit
  key) with the snapshot. The server spools it on its data volume
  (`/openbao/data/.tmp`), which needs that much free space. Without `--confirm-restore` it stops before touching
  OpenBao; take a fresh snapshot first. Into a rebuilt server (a new `init`),
  add `--from-other-cluster`: afterwards it unseals with the key shares, and
  accepts the root token, of the cluster the snapshot came from. The same two
  commands work on Kubernetes (without `--compose`; they use the active server)
  and with `--addr` and a local `bao`.
- *Renew TLS.* The CA and certificate last five years and the CA key is not kept.
  `scripts/openbao-bootstrap.sh tls --tls-dir DIR --renew`, restart `openbao` and
  `openbao-agent`, then unseal.
- *Troubleshoot.* `openbao-agent` stays unhealthy until it has rendered every
  file: `docker compose -p PROJECT logs openbao-agent` names the KV path it cannot
  read (a missing value, or OpenBao still sealed). A stopped Agent after a failed
  login usually means a stale `secret-id`: rerun `approle`, which replaces a
  secret-id OpenBao no longer knows.

The `compose-secrets` CI job (`scripts/compose-secrets-smoke.sh`) runs this on a
real engine for every pull request: it bootstraps twice and checks the second
run changes nothing, starts the gateway from the rendered files, rotates a value
and checks the Agent re-renders it and the recreated gateway takes it. The
gateway's OpenBao transit keyring (`KIONGA_KEY_PROVIDER=openbao`) is not in a
platform release yet; it stays an opt-in of the Helm chart and is off in Compose,
on a single server and in CI.

### Sandboxes

Agent team sandboxes run under gVisor (`runsc`) through `sandbox-manager`, which
holds engine socket access, publishes no port and is reachable only by the gateway
on an internal network. `make local-up` generates `KIONGA_SANDBOX_TOKEN`. The rest
of the stack does not depend on this service.

| Machine | Result |
| --- | --- |
| Engine runs `runsc`, `KIONGA_SANDBOX_IMAGES` lists an image by digest | Sandboxes work |
| `KIONGA_SANDBOX_IMAGES` empty (the local default) | The manager stays up and creates return 503 `sandbox_unavailable`; set it in `.env` |
| Engine has no `runsc` (default on macOS and Windows) | Sandbox tools report `sandbox_unavailable`; there is no fallback |
| Single server (`vm/`) | Off until `agent_teams.sandbox.enabled` in `deployment.json`; `vm/up.py` starts nothing unless a real container runs under gVisor |
| Legacy public overlay | `runsc` is pinned, `public-up.sh` stops unless a real container runs under gVisor, and the preflight rejects the unsafe flag and requires `KIONGA_SANDBOX_IMAGES` |
| Helm | Needs a gVisor RuntimeClass; the chart has no setting for the unsafe flag |

On a Linux host, `sudo make sandbox-runtime-install` is an optional way to install
`runsc` and register it with Docker. It downloads gVisor's release archive, checks
it against a SHA-512 pinned in `scripts/install-runsc.sh`, and installs `runsc`, the
containerd shim and the `gvisor-bin/` directory `runsc` needs beside it. Nothing else runs it. `make sandbox-runtime-verify` starts a container and
reads its kernel release. An engine's runtime list is not proof: Podman lists `runsc`
even when it is not installed.

For development on a machine without gVisor, you can opt in to a weaker runtime by
adding both lines to `.env`, then running `make local-up`:

```bash
KIONGA_SANDBOX_RUNTIME=runc
KIONGA_SANDBOX_ALLOW_UNSAFE_RUNTIME=1
```

This shares the host kernel with code the model wrote, so a kernel exploit escapes
the sandbox. Do not use it with untrusted input. The manager refuses it when
`KIONGA_ENVIRONMENT=production` and logs a warning on every create.

### Secret references

Knowledge bases, API connections, feature stores, storage connections and platform
connections name their credential as `env:NAME`. Each has its own scope, and one
cannot read another's variables. The gateway resolves a name only with the scope's
prefix (`KIONGA_KB_SECRET_*`, `KIONGA_CONNECTION_SECRET_*`, `KIONGA_FEATURE_SECRET_*`,
`KIONGA_STORAGE_SECRET_*` or `KIONGA_PLATFORM_SECRET_*`), a name the scope keeps, or a
name in the scope's `*_SECRET_REFS` allowlist.

| Path | Where the values go |
| --- | --- |
| Single server | Files in `secrets_directory`, listed in `secret_references` in `deployment.json`; with the bundled OpenBao, a field per name at `kionga/secret-references` |
| Helm | One key per name in the Secret `secretReferences.secretName`, listed in `secretReferences.names`; ESO can create it from OpenBao |
| Local Compose | `config/secrets/gateway.env`, one `NAME=value` per line |

The single-server path needs a gateway image with kiongahq/platform#111.

### Operating systems and engine choice

Docker is the default: use Docker Engine with Compose on Linux, or Docker Desktop
on macOS and Windows. On Windows, run the Bash and Make commands inside a WSL 2
Linux distribution with Docker integration enabled; keep checkouts in its Linux
filesystem.

Podman is optional. Use `KIONGA_ENGINE=podman make local-up` after configuring
its rootful engine and a `docker-compose` provider. macOS needs a Podman machine;
Linux and the documented WSL setup use the native Linux engine. The wrapper
selects the Podman socket override and native builds for additional source
contexts. Docker users do not need Podman or this override.

See [OS and engine setup](https://kiongahq.github.io/docs/operations/local/#choose-an-operating-system-and-container-engine)
for the commands, Docker-compatible CLI usage, and validation limits. Keep local
engine preferences and `.env` settings out of version control. Changing engines
does not transfer images or volumes automatically.

For a server or a cluster:

```bash
make public-up DEPLOYMENT=/etc/kionga/deployment.json    # single server
make k8s-tools && make kind-up                           # local Kubernetes
```

## Kubernetes: applications, functions and model endpoints

On Kubernetes every Kionga workload is a self-healing, autoscaling pod:
applications (`<name>.<applications.baseDomain>`), Kionga-native functions
(scale to zero, no OpenFaaS), agents, model endpoints (KServe raw mode) and
pipelines (Kubernetes Jobs). Compose installs keep faasd and Prefect and hide
applications.

Function triggers on Kubernetes: HTTP, async and schedules. A function's
schedule (`spec.schedules`) runs as a CronJob the operator owns, in UTC, one
call per slot through the KEDA HTTP interceptor, never overlapping or retried.
Its pods run the operator image (`KIONGA_FUNCTION_TRIGGER_IMAGE`, set by the
chart) and the `<release>-function-schedules` NetworkPolicy lets them reach
only DNS, the interceptor and function pods. Topic (Kafka) triggers are not
available on Kubernetes: the gateway refuses them and the console disables
them.

1. Install the prerequisites (cert-manager, KEDA, the KEDA HTTP add-on, KServe,
   OpenBao, External Secrets Operator and Reloader), pinned in
   [`helm/prerequisites/versions.env`](helm/prerequisites/versions.env):
   `make k8s-prerequisites CONTEXT=my-cluster`. Then bootstrap OpenBao and seed
   the platform secrets with `scripts/openbao-bootstrap.sh`. See
   [`helm/prerequisites/README.md`](helm/prerequisites/README.md) for OpenBao,
   the ingress controller requirements and the wildcard certificate.
2. Turn the features on in your values: `applications.enabled`,
   `applications.baseDomain`, `applications.tls`, `functions.enabled`,
   `keda.enabled`, `kserve.enabled` (see `helm/production.example.yaml`).
3. Install the chart. Its preflight stops `helm install` and names the first
   missing CRD, ClusterIssuer or wildcard TLS Secret; `helm template` still
   renders offline (`preflight.enforceOffline` checks against `--api-versions`).

### Building images

The operator builds images in the cluster with rootless BuildKit: applications
and functions with a Git `source`, and the images people build on the console's
**Images** page for pipeline steps, agents and everything else. Both need a
registry, and nothing else: image builds also work with
`applications.enabled=false`.

```yaml
applications:
  registry:
    url: registry.example.com/kionga     # builds push below this prefix
    pushSecretName: registry-push        # kubernetes.io/dockerconfigjson in the workload namespace
  build:
    maxConcurrentImageBuilds: 2          # 1 to 20; the others wait
    extraEgress: []                      # add your registry when it is inside the cluster
```

- Setting `registry.url` lowers the workload namespace's Pod Security (below)
  and adds the `<release>-builds` NetworkPolicy, which gives build pods the
  egress they need and no ingress.
- Nodes must be able to pull from the registry. For a private one, set the image
  pull Secret of the chart, and create it in the pipeline namespace too when
  pipeline steps run the images.
- Nodes must allow user namespaces. On Ubuntu 24.04 and later that takes
  `kernel.apparmor_restrict_unprivileged_userns=0`.
- A private Git repository needs a Secret in the workload namespace with a
  read-only token under the key `token` and the label
  `kionga.dev/workload-secret=true`.
- Image builds need a platform release that has them. An older operator ignores
  the setting, and an older chart leaves the feature off.

### Kubernetes CRDs

Every `config/crd/kionga.dev_kionga*.yaml` except `kionga.dev_toolsandconnections.yaml`
is generated by controller-gen from the operator's Go types in kiongahq/platform
(`config/crd` there). Copy them from the platform release you deploy; do not
edit them here.

With `applications.registry.url` set (source and image builds), the workload namespace
enforces Pod Security `privileged`, because rootless BuildKit needs unconfined
seccomp and AppArmor. Otherwise, with `kserve.enabled`, it enforces `baseline`,
because KServe's predictor containers set no seccomp profile. `restricted` is
always warned and audited, and is enforced when neither is on.

The chart installs `config/crd` (rendered from `helm/kionga/files/crds`, a link to
it) and keeps them on uninstall. CRDs applied earlier with `kubectl apply -f
config/crd` must be adopted once before the first install with `crds.install`
on:

```bash
for crd in $(kubectl get crd -o name | grep '\.kionga\.dev$'); do
  kubectl label "$crd" app.kubernetes.io/managed-by=Helm --overwrite
  kubectl annotate "$crd" meta.helm.sh/release-name=kionga meta.helm.sh/release-namespace=kionga-system --overwrite
done
```

Or set `crds.install=false` and keep applying them yourself. Installs that build
images (`applications.registry.url`) then also need `kiongaimagebuilds.kionga.dev`.

### Managed operations

With `operations.access.enabled`, the chart grants the Kionga operations team
(subjects from your identity provider, plus a ServiceAccount) read access to
Kionga's objects, logs and events and the right to restart and roll out Kionga
Deployments. No Secret access unless `allowSecretRead`, never exec or
port-forward. Every grant is labelled `kionga.dev/access=operations`:
`kubectl get roles,rolebindings,clusterroles,clusterrolebindings -A -l kionga.dev/access=operations`.

`make support-bundle CONTEXT=my-cluster` writes a tarball with versions, the Helm
release, Kionga resource status, events, pod status and recent logs. It never
reads Secrets and redacts credentials; review it before sending.

### Credential rewrap

`gateway rewrap` re-encrypts stored Hugging Face and GitHub tokens with the
configured key provider, for example after turning on
`secretStore.openbao.transit`. On Kubernetes run it through the chart, not
`kubectl exec`: the gateway image is distroless, so files written to a pod's
`/tmp` cannot be copied out and vanish with the pod. `credentialRewrap` (off by
default) renders a one-off Job with the gateway's environment, Secret mounts,
ServiceAccount and network access, and keeps its job directory (snapshot,
`progress.log`, `report.md`, `before_after.csv`, `applied.jsonl`) on a
PersistentVolumeClaim. Each step is a `helm upgrade` with the same values plus:

```bash
--set credentialRewrap.enabled=true,credentialRewrap.mode=dry-run,credentialRewrap.jobDir=2026-11-29-plan
--set credentialRewrap.enabled=true,credentialRewrap.mode=report,credentialRewrap.jobDir=2026-11-29-plan
--set credentialRewrap.enabled=true,credentialRewrap.mode=apply,credentialRewrap.jobDir=2026-11-29-apply
--set credentialRewrap.enabled=true,credentialRewrap.mode=report,credentialRewrap.jobDir=2026-11-29-apply
# only to undo the apply run:
--set credentialRewrap.enabled=true,credentialRewrap.mode=restore,credentialRewrap.jobDir=2026-11-29-apply
```

Follow a run with `kubectl -n kionga-system logs -f job/kionga-rewrap-<mode>-<jobDir>`
(a long release name gets a hashed Job name instead: find it with
`kubectl get jobs -l kionga.dev/rewrap-job-dir=<jobDir>`).
`dry-run` and `apply` create `jobDir` and stop if it exists, so give each run a
new one. `report` prints the directory listing and `report.md` from the claim
with a shell image (default `applications.build.image`, pinned) and no network
or credentials; with `credentialRewrap.reader.holdSeconds=600` its pod stays up
so `kubectl cp kionga-system/<pod>:/var/lib/kionga/credential-rewrap/<jobDir> ./<jobDir>`
copies the whole directory, snapshot included. The chart creates
`<release>-credential-rewrap` (`storage.size`, `storage.storageClass`) unless
`storage.existingClaim` names yours, and keeps it when the feature is turned off
or the release is removed: delete it once no restore can be needed. Set
`credentialRewrap.enabled=false` when done: a Job's pod template cannot change,
so an upgrade that changes the gateway image or configuration while a Job is
rendered fails with `field is immutable`. `maxRows` and `maxBytes` raise the
apply limits and need a gateway release with `--max-rows` and `--max-bytes`.

### Live-cluster lane

The **Kubernetes e2e** workflow (`.github/workflows/kubernetes-e2e.yml`, run it
from the Actions tab) builds images from the selected component refs, installs
the prerequisites and the chart on kind with sslip.io host names, and runs
`scripts/e2e-runtime.py`: an application answers at its host, a deleted pod
recovers, load scales it up, a function scales to zero and wakes, a function
schedule fires through a CronJob and is removed with the schedule, an agent and a
model become Ready and the model predicts, a pipeline runs through the Jobs
executor, and an image written as a Dockerfile is built, pushed to the lane's
registry and run from its digest as an application and as a pipeline step. The lane installs OpenBao and External Secrets Operator, bootstraps
and seeds OpenBao, and creates every platform Secret from it; the secret steps
check that each ExternalSecret is Ready, that a value rotated in OpenBao rolls
the gateway, and that an application loads a workload secret from OpenBao.
Then the credential steps: a Hugging Face and a GitHub token (fake values, checked
by `kind/ci/fake-hubs.py`, which CoreDNS answers for both providers) are stored
through the gateway with the static key; `kind/ci/transit-values.yaml` moves the
credential key to OpenBao transit and both tokens still open; the
`credentialRewrap` Job runs dry-run, apply, report (job folder copied out with
`kubectl cp`), a second dry run with nothing left, restore and apply again; and
an OpenBao snapshot is taken, a value written after it, and the restore removes
it while every ExternalSecret syncs again. It cannot pass until the operator controllers and the applications API
are in kiongahq/platform; until then, dispatch it with `platform_ref` set to their
branch. Locally, `scripts/kind-ci-up.sh` does the same on Linux with Docker.

### Rehearse a release on disposable Kind

Run **Kubernetes e2e** manually with `rehearse` enabled and immutable component
commits. This mode requires a fresh GitHub-hosted runner. It verifies the
checksums of both published chart archives, boots v0.2.2 with the earlier
operator, upgrades to v0.2.3, rolls back to revision 1 and reapplies v0.2.3.
The patched gateway stays in place. Each revision must serve traffic and
complete a Dex login, user identity check, admin denial and logout over TLS.
The cluster includes Redis for feature checks and Kafka with Karapace for the
integration workers. The test restores a PostgreSQL dump into a separate database and backs up and
restores model objects into a fresh bucket, checking keys and SHA-256 hashes.
Only synthetic data is used. The normal runtime suite follows the final upgrade.

These are source-built images in the runner's local registry. This test does
not prove that release images can be pulled, that an external identity provider
works, or that a production backup meets a recovery time objective.

### Test the published images

The **Release rehearsal** workflow checks `kind/ci/release/images.yaml` on fresh
Linux runners. It pulls and verifies all twelve references before starting a
separate Kind cluster. The cluster uses the published chart archives and
registry images rather than building Kionga from source. Only the MLflow test
fixture is built locally. The previous operator is from `previous.yaml`;
rollback restores that operator and the previous chart, not the old gateway.
The workflow repeats the Dex, restore and runtime checks after installing the
candidate. Workspace images are pulled, not interactively tested.

The Actions identity needs package read access. Its short-lived registry file
stays on the runner and in the two disposable namespaces. For a self-hosted
installation, supply your own pull credentials and site configuration. A CI
result does not verify your registry account, storage class or identity provider.

### Verify a staged self-hosted release

Use a clean staging cluster with the chart and image digests you intend to ship.
Kind builds from source and does not validate registry access. Record the chart
checksum, values revision and image digests before testing. With test identities
and a project accessible to the administrator but not the user, run:

```bash
python3 scripts/verify-production.py --context staging \
  --origin https://kionga.example.com \
  --workspace-host https://user.workspaces.example.com \
  --admin-token-file /secure/admin-token --user-token-file /secure/user-token \
  --forbidden-project restricted-test --expect-monitoring --test-workspace-handoff
```

Replace the example origins with the control and provisioned workbench hosts.
For `workspaceIngress.enabled=false`, replace `--workspace-host URL` with
`--no-workspace-ingress` and omit `--test-workspace-handoff`. This keeps the
control ingress, same-origin denial and workload isolation checks. Omit
`--expect-monitoring` if monitoring is disabled. Handoff creates and revokes a
test session. The verifier checks the served TLS certificates, not Secret data.
It requires the current rollout to be available, not just the previous pods.

Before admitting users, also verify sign-in through your identity provider,
restore backups into an isolated environment, and rehearse rollback to your
previous chart and image digests. Record the recovery time and repeat the
acceptance checks after rollback. Do not run destructive recovery drills on a
live installation.

## Documentation

- Product documentation: [Install Kionga](https://kiongahq.github.io/docs/getting-started/installation/),
  [Run locally](https://kiongahq.github.io/docs/operations/local/),
  [Single server](https://kiongahq.github.io/docs/operations/public-vm/),
  [Deploy on Kubernetes](https://kiongahq.github.io/docs/operations/managed-kubernetes/)
  and [Single sign-on](https://kiongahq.github.io/docs/operations/single-sign-on/)
- Engineering handbook: [https://kiongahq.github.io/docs/engineering/](https://kiongahq.github.io/docs/engineering/)
- How this repository is laid out: [ARCHITECTURE.md](ARCHITECTURE.md)

## Contributing

See [CONTRIBUTING.md](CONTRIBUTING.md) for the development setup, the checks CI
runs and the commit conventions.

## License

[MIT](LICENCE) © Kionga contributors

### Shared agent runtime authentication

Compose gives the gateway `KIONGA_AGENT_RUNTIME_TOKEN` with the same value as
the shared agent runtime's `KIONGA_INTERNAL_TOKEN`. Set `KIONGA_INTERNAL_TOKEN`
in `.env` for both; public mode requires a non-development value. After rotating
it, recreate both `gateway` and `agent-runtime`. This wiring requires
kiongahq/platform#118.

The Compose runtime is shared and does not isolate credentials between agents.
On Kubernetes, the operator creates a separate runtime Secret in each agent's
namespace; the gateway reads that agent's Secret when invoking it.
