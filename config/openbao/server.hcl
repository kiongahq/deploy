# The bundled OpenBao of the Compose and single-server installs: one server on
# integrated Raft storage, TLS from the private CA scripts/openbao-bootstrap.sh
# tls makes. Never dev mode. Seal: Shamir, so the server starts sealed after
# every restart and scripts/openbao-bootstrap.sh unseal opens it.
ui = false

api_addr     = "https://openbao:8200"
cluster_addr = "https://openbao:8201"

listener "tcp" {
  address         = "0.0.0.0:8200"
  cluster_address = "0.0.0.0:8201"
  tls_cert_file   = "/run/openbao/tls/tls.crt"
  tls_key_file    = "/run/openbao/tls/tls.key"
  tls_min_version = "tls12"
}

storage "raft" {
  path    = "/openbao/data"
  node_id = "openbao"
}
