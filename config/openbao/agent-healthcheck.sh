#!/bin/sh
# Healthy once the Agent has rendered every file it is configured to render.
# /etc/openbao/expected-files lists them, one path per line (scripts/openbao_agent.py).
set -eu
while IFS= read -r file; do
  [ -z "$file" ] || [ -s "$file" ] || exit 1
done </etc/openbao/expected-files
