#!/usr/bin/env bash
# One-command public deployment: the local stack plus TLS + OIDC edge.
# Run on the VM from the repository root:  ./public-up.sh
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$ROOT"

# Production uses non-secret deployment JSON. Secrets come from the bundled
# OpenBao by default, or from files you deliver (vm/up.py, "secrets" in
# deployment.json). The old demo overlay is retained only behind an explicit
# acknowledgement.
if [[ "${KIONGA_LEGACY_PUBLIC_DEPLOY:-0}" != 1 ]]; then
  [[ $# -eq 1 ]] || { echo "Usage: bash public-up.sh /etc/kionga/deployment.json (see https://kiongahq.github.io/docs/operations/public-vm/)" >&2; exit 1; }
  exec python3 vm/up.py "$1"
fi
echo "WARNING: legacy development-derived public overlay; not the supported production path" >&2

if [[ ! -f .env ]]; then
  echo "error: .env not found. Copy .env.example to .env and fill it in." >&2
  exit 1
fi
set -a; source .env; set +a
# A .env from before the gateway had its own blog media user: generate the user's
# keys once and keep them in .env, so the upgrade needs no manual step.
# objectstore-init then creates the user. The values are never printed.
if [[ -z "${BLOG_MEDIA_OBJECTSTORE_ACCESS_KEY:-}" && -z "${BLOG_MEDIA_OBJECTSTORE_SECRET_KEY:-}" ]]; then
  BLOG_MEDIA_OBJECTSTORE_ACCESS_KEY="$(python3 -c 'import secrets; print(secrets.token_hex(24))')"
  BLOG_MEDIA_OBJECTSTORE_SECRET_KEY="$(python3 -c 'import secrets; print(secrets.token_hex(24))')"
  export BLOG_MEDIA_OBJECTSTORE_ACCESS_KEY BLOG_MEDIA_OBJECTSTORE_SECRET_KEY
  printf '\n# Blog media user of the gateway (added by public-up.sh; objectstore-init creates it).\nBLOG_MEDIA_OBJECTSTORE_ACCESS_KEY=%s\nBLOG_MEDIA_OBJECTSTORE_SECRET_KEY=%s\n' \
    "$BLOG_MEDIA_OBJECTSTORE_ACCESS_KEY" "$BLOG_MEDIA_OBJECTSTORE_SECRET_KEY" >>.env
  echo "==> added BLOG_MEDIA_OBJECTSTORE_ACCESS_KEY and BLOG_MEDIA_OBJECTSTORE_SECRET_KEY to .env: the gateway's own blog media user"
elif [[ -z "${BLOG_MEDIA_OBJECTSTORE_ACCESS_KEY:-}" || -z "${BLOG_MEDIA_OBJECTSTORE_SECRET_KEY:-}" ]]; then
  echo "error: set both BLOG_MEDIA_OBJECTSTORE_ACCESS_KEY and BLOG_MEDIA_OBJECTSTORE_SECRET_KEY in .env, or neither to generate them" >&2
  exit 1
fi
# Where secrets come from: openbao (what .env.example sets for new installs)
# takes the secrets listed by `python3 scripts/openbao_agent.py names` from the
# bundled OpenBao and refuses them in .env; env, or no KIONGA_SECRETS at all (a
# .env written before OpenBao was bundled), keeps every secret in .env.
export KIONGA_SECRETS="${KIONGA_SECRETS:-env}"
# Every required setting is present, no credential is a local default, and no
# secret OpenBao owns is also in .env. The public-preflight service in
# compose.public.yaml runs the same script.
sh scripts/public-preflight.sh
# The preflight service cannot see the engine, so the host starts a probe container.
KIONGA_ENGINE=docker bash scripts/check-sandbox-runtime.sh

compose=(docker compose -f compose.yaml -f compose.public.yaml)
project="${COMPOSE_PROJECT_NAME:-kionga}"

# Bring up the bundled OpenBao and stop unless it is bootstrapped and unsealed.
# Initializing writes the unseal keys, so that step stays the operator's.
start_openbao() {
  local state bootstrap status path paths="" spec seeds=""
  state="${KIONGA_OPENBAO_STATE:-$ROOT/.local-state/openbao}"
  export KIONGA_OPENBAO_STATE="$state"
  bootstrap=(env "KIONGA_COMPOSE=docker compose" bash scripts/openbao-bootstrap.sh)
  ( umask 077; mkdir -p "$state/approle" )
  "${bootstrap[@]}" tls --tls-dir "$state/tls"
  python3 scripts/openbao_agent.py render --out "$state/agent" --interval "${KIONGA_OPENBAO_RENDER_SECONDS:-60}"
  echo "==> starting OpenBao"
  "${compose[@]}" up -d openbao
  status="$("${bootstrap[@]}" status --compose "$project")" || status="openbao unreachable"
  if [[ "$status" == *"initialized=true sealed=false" && -s "$state/approle/role-id" && -s "$state/approle/secret-id" ]]; then
    return 0
  fi
  for path in $(python3 scripts/openbao_agent.py paths); do paths+=" --agent-path $path"; done
  for spec in $(python3 scripts/openbao_agent.py seeds); do seeds+=" --generate $spec"; done
  cat >&2 <<HELP
error: OpenBao is not ready ($status). Nothing else was started.

First time, initialize it and create the Agent's login. KEYS is a private file
that will hold the unseal keys and the root token; keep it off this server:
  scripts/openbao-bootstrap.sh all --compose $project --key-file KEYS --approle-dir $state/approle$paths
Then write the secrets. Put your break-glass password in DIR/gateway/KIONGA_LOCAL_PASSWORD:
  scripts/openbao-bootstrap.sh seed --compose $project --key-file KEYS --from-dir DIR$seeds

After a restart OpenBao is sealed. Open it and run this script again:
  scripts/openbao-bootstrap.sh unseal --compose $project --key-file KEYS

To keep every secret in .env instead, set KIONGA_SECRETS=env.
HELP
  exit 1
}

if [[ "$KIONGA_SECRETS" == openbao ]]; then
  # Set and empty: compose.public.yaml then accepts the secrets OpenBao owns as absent.
  export KIONGA_SECRETS_IN_OPENBAO=
  compose+=(-f compose.secrets.yaml -f compose.public.secrets.yaml --profile secrets)
  start_openbao
fi

echo "==> validating configuration"
"${compose[@]}" config --quiet

echo "==> building platform images"
"${compose[@]}" build

echo "==> starting the stack"
if ! "${compose[@]}" up -d; then
  if [[ "$KIONGA_SECRETS" == openbao ]]; then
    echo "error: the stack did not start. If openbao-agent is unhealthy, a secret is missing in OpenBao or its login failed: check 'docker compose logs openbao-agent'." >&2
  fi
  exit 1
fi

echo "==> creating Kafka topics"
KAFKA_BROKER=localhost:9092 ./scripts/local-topics.sh || true

echo "==> waiting for the gateway"
for _ in $(seq 1 60); do
  if "${compose[@]}" exec -T caddy wget -q -O /dev/null "http://gateway:8080/api/v1/health"; then
    echo "==> platform is up: https://${KIONGA_DOMAIN}"
    exit 0
  fi
  sleep 2
done
echo "error: gateway did not become healthy; check 'docker compose logs gateway'" >&2
exit 1
