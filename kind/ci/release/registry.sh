#!/usr/bin/env bash
# Job-scoped registry credentials only. Application secrets stay in OpenBao.
set -euo pipefail
[[ ${GITHUB_ACTIONS:-} == true && ${RUNNER_ENVIRONMENT:-} == github-hosted ]]
[[ ${PUBLISHED_IMAGES:-} == true && ${REHEARSE:-} == true ]]
[[ $1 == kionga-system || $1 == kionga-workloads ]]
[[ $(kind get clusters) == kionga-e2e && $(kubectl config current-context) == kind-kionga-e2e ]]
kubectl --context kind-kionga-e2e -n "$1" create secret docker-registry ghcr-pull \
  --from-file=".dockerconfigjson=$RUNNER_TEMP/registry/config.json"
