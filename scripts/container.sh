#!/usr/bin/env bash
# Select the local engine without changing other projects' Docker contexts.
set -euo pipefail
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
engine="${KIONGA_ENGINE:-}"
if [[ -z "$engine" && -f "$ROOT/.local-state/container-engine" ]]; then
  engine="$(cat "$ROOT/.local-state/container-engine")"
fi
engine="${engine:-docker}"
# Local generated secrets from make local-up, so every compose call (make
# langflow-up recreates the gateway) renders the same values. A variable set in
# the shell wins. public-up.sh calls docker compose directly and never reads this.
if [[ "${1:-}" == compose && -f "$ROOT/.local-state/secrets.env" ]]; then
  while IFS= read -r line; do
    # TRACE_PROXY_KEYS is single-quoted JSON, so the shell and Compose both read it.
    [[ "$line" =~ ^(POSTGRES_PASSWORD|JUPYTER_TOKEN|IDE_PASSWORD|KIONGA_WORKSPACE_JOB_TOKEN|KIONGA_SANDBOX_TOKEN|TRACE_PROXY_PROJECT_KEY|SERVING_OBJECTSTORE_ACCESS_KEY|SERVING_OBJECTSTORE_SECRET_KEY|BLOG_MEDIA_OBJECTSTORE_ACCESS_KEY|BLOG_MEDIA_OBJECTSTORE_SECRET_KEY)=([A-Za-z0-9._~-]+)$ ]] ||
      [[ "$line" =~ ^(TRACE_PROXY_KEYS)=\'([^\']+)\'$ ]] || continue
    [[ -n "${!BASH_REMATCH[1]:-}" ]] || export "${BASH_REMATCH[1]}=${BASH_REMATCH[2]}"
  done <"$ROOT/.local-state/secrets.env"
fi
# Secrets from OpenBao (make local-up SECRETS=openbao): every compose call on
# compose.yaml also takes compose.secrets.yaml and the secrets profile, so make
# langflow-up or make local-down never fall back to the variables it replaces.
secrets_mode="${KIONGA_SECRETS:-}"
if [[ -z "$secrets_mode" && -f "$ROOT/.local-state/secrets-mode" ]]; then
  secrets_mode="$(cat "$ROOT/.local-state/secrets-mode")"
fi
base="" overlay=()
if [[ "${1:-}" == compose && "${2:-}" == -f && -f "${3:-}" && "$(realpath "$3")" == "$ROOT/compose.yaml" ]]; then
  base="$3"
  shift 3
  if [[ "$secrets_mode" == openbao ]]; then
    overlay=(-f "$ROOT/compose.secrets.yaml")
    export COMPOSE_PROFILES="${COMPOSE_PROFILES:+$COMPOSE_PROFILES,}secrets"
  fi
fi
case "$engine" in
  docker)
    if [[ -n "$base" ]]; then
      exec docker compose -f "$base" ${overlay[@]+"${overlay[@]}"} "$@"
    fi
    exec docker "$@"
    ;;
  podman)
    export PODMAN_COMPOSE_PROVIDER="${PODMAN_COMPOSE_PROVIDER:-docker-compose}"
    export KIONGA_ENGINE_SOCKET="${KIONGA_ENGINE_SOCKET:-/run/podman/podman.sock}"
    if [[ -n "$base" ]]; then
      if [[ "${1:-}" == build ]]; then
        shift
        exec python3 "$ROOT/scripts/podman-build.py" "$base" "$ROOT/compose.podman.yaml" "$@"
      fi
      exec podman compose -f "$base" -f "$ROOT/compose.podman.yaml" ${overlay[@]+"${overlay[@]}"} "$@"
    fi
    if [[ "${1:-}" == compose ]]; then
      shift
      exec podman compose "$@"
    fi
    exec podman "$@"
    ;;
  *) printf 'Unsupported KIONGA_ENGINE: %s\n' "$engine" >&2; exit 1 ;;
esac
