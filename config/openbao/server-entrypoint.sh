#!/bin/sh
# Entrypoint of the bundled OpenBao server (compose.yaml, vm/compose.openbao.yaml).
#
# The certificate and key are files on the host, owned by whoever ran
# scripts/openbao-bootstrap.sh tls, mode 600. The server runs as the image's
# openbao user, which cannot read them. So this starts as root with four
# capabilities, copies the three files into a private tmpfs, hands the tmpfs and
# the data volume to openbao, and drops to that user for good.
set -eu
umask 077
mkdir -p /run/openbao/tls
for name in ca.crt tls.crt tls.key; do
  [ -s "/kionga/tls/$name" ] || { echo "openbao: /kionga/tls/$name is missing; run scripts/openbao-bootstrap.sh tls" >&2; exit 1; }
  cp "/kionga/tls/$name" "/run/openbao/tls/$name"
done
chown -R openbao:openbao /run/openbao /openbao/data
exec su-exec openbao bao server -config=/etc/openbao/server.hcl
