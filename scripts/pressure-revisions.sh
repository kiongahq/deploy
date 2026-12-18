#!/usr/bin/env bash
# Pressure only, after workspace.sh has cloned fresh checkouts into a hosted runner.
set -euo pipefail
: "${KIONGA_SRC:?Expected a CI workspace}"

pin_revision() {
  local repo="$1" revision="$2"
  [[ -n "$revision" ]] || return 0
  if [[ ! "$revision" =~ ^[0-9a-f]{40}$ ]]; then
    echo "$repo needs a full commit SHA" >&2
    exit 1
  fi
  git -C "$KIONGA_SRC/$repo" checkout --detach "$revision"
}

pin_revision pipeline-runner "${RUNNER_SHA:-}"
pin_revision workspace "${WORKSPACE_SHA:-}"

version=$(sed -n 's/^ARG MLFLOW_VERSION=v//p' mlflow/Dockerfile)
if [[ -z "$version" ]] || ! grep -Fxq "mlflow==$version" "$KIONGA_SRC/pipeline-runner/requirements.txt" ||
   ! grep -Fq "\"mlflow==$version\"" "$KIONGA_SRC/workspace/jupyter/Dockerfile"; then
  echo "Match pipeline-runner and workspace to MLflow $version in mlflow/Dockerfile" >&2
  exit 1
fi
echo "MLflow $version matched for tracking, serving, training and Jupyter."
