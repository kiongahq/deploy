#!/usr/bin/env bash
# Live check of the Compose secrets profile (the compose-secrets job in
# .github/workflows/ci.yml). It uses the functions of scripts/local-up.sh, so it
# runs exactly what `make local-up SECRETS=openbao` runs, and then proves:
#   1. OpenBao starts (Raft, TLS, no dev mode), is initialized, unsealed and
#      configured, and the Agent's AppRole files are written.
#   2. A second bootstrap changes nothing: OpenBao's mounts, policy, role,
#      secret-ids, transit key and KV versions, and every file in the state
#      directory, are identical before and after.
#   3. The gateway starts from Agent-rendered files: its variables are empty, the
#      *_FILE variables name the files, and it accepts the break-glass password
#      that only the rendered file holds.
#   3a. The gateway's blog media keys are the generated scoped user's, not the
#      object store's root keys, and against the real store they can put, get
#      and delete under media/ in kionga-blog-media and nothing else.
#   4. A value rotated in KV is re-rendered within the render interval, and the
#      recreated gateway takes the new value and refuses the old one.
#   5. `openbao-bootstrap.sh snapshot` streams a snapshot larger than the
#      server's 16 MiB /tmp to a mode-600 host file and never overwrites one;
#      `restore` refuses without --confirm-restore, and with it brings back a KV
#      value rotated after the snapshot.
# It needs a container engine and the platform checkout under KIONGA_SRC. Secret
# values never reach stdout, stderr or an argument: they are compared as hashes,
# and the one value a login needs travels through a mode-600 file.
set -Eeuo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
export KIONGA_OPENBAO_RENDER_SECONDS="${KIONGA_OPENBAO_RENDER_SECONDS:-5}"
WORK="${KIONGA_SMOKE_WORK:-$(mktemp -d)}"
# shellcheck source=scripts/local-up.sh
source "$ROOT/scripts/local-up.sh"
set -Eeuo pipefail
KEY_FILE="$OPENBAO_STATE/init.json"

step() { printf '\n==> %s\n' "$*"; }
smoke_fail() { printf 'compose-secrets smoke: %s\n' "$*" >&2; diagnostics; exit 1; }
sha() { python3 -c 'import hashlib, sys; print(hashlib.sha256(sys.stdin.buffer.read().rstrip(b"\n")).hexdigest())'; }

# bao_root ARGS...: the bao CLI in the openbao container with the root token,
# which travels on stdin like scripts/openbao-bootstrap.sh sends it.
bao_root() {
  python3 -c 'import json, sys; print(json.load(open(sys.argv[1]))["root_token"])' "$KEY_FILE" |
    compose exec -T openbao sh -c 'IFS= read -r t; BAO_TOKEN="$t"; export BAO_TOKEN; exec bao "$@"' sh "$@"
}

# What a rerun must not change: names, versions, policies and accessors only.
# One line per item, "label hash", so a difference names the item that moved.
# Responses are reduced to their data: request ids change on every call. Any
# read that fails stops the run, so an empty answer can never match itself.
data_of() {
  python3 -c 'import json, sys
d = json.load(sys.stdin)
print(json.dumps(d.get("data", d) if isinstance(d, dict) else d, sort_keys=True))'
}
read_data() { bao_root read -format=json "$1" | data_of | sha; }
list_data() { bao_root list -format=json "$1" | data_of | sha; }
mount_data() { bao_root "$1" list -format=json | data_of | sha; }
transit_data() {
  bao_root read -format=json transit/keys/kionga-credential | python3 -c \
    'import json, sys; d = json.load(sys.stdin)["data"]; print(d["latest_version"], d["derived"], d["type"])'
}
kv_version() {
  bao_root kv metadata get -format=json -mount=kionga "$1" | python3 -c \
    'import json, sys; d = json.load(sys.stdin)["data"]; print(d["current_version"], d["updated_time"])'
}
item() { # item LABEL COMMAND...
  local label="$1" value
  shift
  value="$("$@")" || smoke_fail "could not read $label"
  printf '%s %s\n' "$label" "$value"
}
fingerprint() {
  local path
  item mounts mount_data secrets
  item auths mount_data auth
  item agent-policy read_data sys/policies/acl/kionga-agent-read
  item agent-role read_data auth/approle/role/kionga-agent
  item secret-ids list_data auth/approle/role/kionga-agent/secret-id
  item transit-key transit_data
  for path in $(python3 "$ROOT/scripts/openbao_agent.py" paths); do
    item "kv/$path" kv_version "$path"
  done
  find "$OPENBAO_STATE" -type f ! -name '*.new' | LC_ALL=C sort | while IFS= read -r path; do
    printf 'file/%s %s %s\n' "${path#"$OPENBAO_STATE"/}" "$(stat -c %a "$path")" "$(sha <"$path")"
  done
}

# bulk_write PATH BYTES: incompressible filler (base64 of BYTES random bytes)
# written to kionga/PATH, the value on stdin after the token.
bulk_write() {
  { python3 -c 'import json, sys; print(json.load(open(sys.argv[1]))["root_token"])' "$KEY_FILE"
    openssl rand -base64 "$2" | tr -d '\n'; } |
    compose exec -T openbao sh -c 'IFS= read -r t; BAO_TOKEN="$t"; export BAO_TOKEN; exec bao "$@"' sh \
      kv put -mount=kionga "$1" "blob=-" >/dev/null
}

file_hash() { compose exec -T openbao-agent cat "/run/kionga/secrets/$1" | sha; }
kv_hash() { bao_root kv get -mount=kionga -field="$2" "$1" | sha; }

login() { # login PASSWORD_FILE -> ok or refused
  local headers
  headers="$(curl -sS -o /dev/null -D - --max-time 10 --data-urlencode username=admin \
    --data-urlencode "password@$1" "http://127.0.0.1:$GATEWAY_PORT/auth/local/login" | tr -d '\r')"
  if grep -qi '^set-cookie: ' <<<"$headers" && ! grep -qi '^location: .*error=' <<<"$headers"; then
    echo ok
  else
    echo refused
  fi
}

wait_ready() {
  local deadline=$((SECONDS + ${KIONGA_SMOKE_READY_SECONDS:-300}))
  until curl -fsS --max-time 3 "http://127.0.0.1:$GATEWAY_PORT/api/v1/ready" >/dev/null 2>&1; do
    ((SECONDS < deadline)) || smoke_fail "the gateway did not become ready"
    sleep 3
  done
}

step "Selecting OpenBao and generating the other local secrets"
select_secrets_mode openbao
refuse_openbao_names
ensure_local_secrets
GATEWAY_PORT="${GATEWAY_PORT:-8080}"

step "Pulling OpenBao"
compose pull --quiet openbao

step "Bootstrapping OpenBao (first run)"
ensure_openbao || smoke_fail "the first bootstrap failed"
[[ "$(stat -c %a "$KEY_FILE")" == 600 ]] || smoke_fail "the key file is not mode 600"
for name in role-id secret-id; do
  [[ "$(stat -c %a "$OPENBAO_STATE/approle/$name")" == 600 ]] || smoke_fail "approle/$name is not mode 600"
done
bash "$ROOT/scripts/openbao-bootstrap.sh" status --compose kionga | grep -qx 'openbao initialized=true sealed=false' ||
  smoke_fail "OpenBao is not initialized and unsealed"
if compose exec -T openbao sh -c 'ps -o args 2>/dev/null || cat /proc/1/cmdline' | grep -q -- '-dev'; then
  smoke_fail "OpenBao runs in dev mode"
fi
# vm/up.py and the commands it prints reach the single-server stack the same way:
# `compose -p PROJECT exec` and `compose -p PROJECT ps`, with no Compose file.
# Prove that reads no file: the engine wrapper runs from a copy with no
# .local-state (so it exports no generated secret), with a clean environment,
# from the repository root, where loading compose.yaml would stop on the unset
# POSTGRES_PASSWORD, and from a directory with no Compose file. status runs exec;
# init on an initialized server runs ps and exec and changes nothing.
mkdir -p "$WORK/scripts"
cp "$ROOT/scripts/container.sh" "$WORK/scripts/container.sh"
# Output is captured first: grep -q would stop reading early and, with pipefail,
# turn the bootstrap's SIGPIPE into a failure.
by_name() { # by_name DIR ARGS...: the bootstrap from DIR with a clean environment
  local dir="$1"
  shift
  ( cd "$dir" && env -i PATH="$PATH" HOME="$HOME" KIONGA_COMPOSE="bash $WORK/scripts/container.sh compose" \
      bash "$ROOT/scripts/openbao-bootstrap.sh" "$@" 2>&1 )
}
for dir in "$ROOT" "$WORK"; do
  out="$(by_name "$dir" status --compose kionga)" || smoke_fail "status by project name failed from $dir: $out"
  [[ "$out" == *"openbao initialized=true sealed=false"* ]] || smoke_fail "status by project name from $dir said: $out"
  out="$(by_name "$dir" init --compose kionga --key-file "$KEY_FILE")" || smoke_fail "init by project name failed from $dir: $out"
  [[ "$out" == *"already initialized"* && "$out" == *"openbao is unsealed"* ]] || smoke_fail "init by project name from $dir said: $out"
done
echo "the bootstrap reaches a Compose project by name alone, reading no Compose file"
before="$(fingerprint)" || exit 1

step "Bootstrapping OpenBao again: nothing may change"
ensure_openbao || smoke_fail "the second bootstrap failed"
after="$(fingerprint)" || exit 1
if [[ "$before" != "$after" ]]; then
  diff <(printf '%s\n' "$before") <(printf '%s\n' "$after") >&2 || true
  smoke_fail "the second bootstrap changed OpenBao or its files (the lines above)"
fi
printf '%s\n' "$after" | cut -d' ' -f1 | tr '\n' ' ' | sed 's/^/second run changed none of: /'; echo

step "Building and starting the gateway from Agent-rendered files"
compose build gateway objectstore-init
compose up --detach --no-build gateway || smoke_fail "the gateway and its dependencies did not start"
wait_ready
container="$(compose ps -q gateway)"
"${ENGINE[@]}" inspect -f '{{json .Config.Env}}' "$container" | python3 -c '
import json, sys
env = dict(item.split("=", 1) for item in json.load(sys.stdin))
for name in ("OIDC_CLIENT_SECRET", "KIONGA_LOCAL_PASSWORD", "KIONGA_CREDENTIAL_KEY", "KIONGA_SANDBOX_TOKEN",
             "KIONGA_AGENT_DESIGNER_RUNNER_TOKEN"):
    assert env.get(name) == "", f"{name} still carries a value"
    assert env.get(name + "_FILE") == "/run/kionga/secrets/" + name, f"{name}_FILE is not the rendered file"
print("the gateway reads every OpenBao secret from its file")
' || smoke_fail "the gateway environment is wrong"
for item in gateway/OIDC_CLIENT_SECRET:gateway:OIDC_CLIENT_SECRET gateway/KIONGA_LOCAL_PASSWORD:gateway:KIONGA_LOCAL_PASSWORD \
            dex/OIDC_CLIENT_SECRET:gateway:OIDC_CLIENT_SECRET sandbox-manager/KIONGA_SANDBOX_TOKEN:sandbox:KIONGA_SANDBOX_TOKEN; do
  IFS=: read -r file path key <<<"$item"
  [[ "$(file_hash "$file")" == "$(kv_hash "$path" "$key")" ]] || smoke_fail "$file does not hold kionga/$path $key"
done
# Only the reader's group may read its files: owner root, the reader's group, 0440.
for item in gateway:65532 dex:1001 sandbox-manager:0 agent-designer-runner:65534; do
  service="${item%%:*}" gid="${item##*:}"
  for path in $(compose exec -T openbao-agent sh -c "ls /run/kionga/secrets/$service"); do
    mode="$(compose exec -T openbao-agent stat -c '%u:%g %a' "/run/kionga/secrets/$service/$path")"
    [[ "$mode" == "0:$gid 440" ]] || smoke_fail "$service/$path is $mode, not 0:$gid 440"
  done
done
if compose exec -T -u 12345:12345 openbao-agent cat /run/kionga/secrets/gateway/KIONGA_LOCAL_PASSWORD >/dev/null 2>&1; then
  smoke_fail "a user outside the gateway's group can read the gateway's secret files"
fi
echo "each reader's files are 0440 in its own group; other users are refused"
password="$WORK/password"
( umask 077; compose exec -T openbao-agent cat /run/kionga/secrets/gateway/KIONGA_LOCAL_PASSWORD >"$password" )
[[ "$(login "$password")" == ok ]] || smoke_fail "the gateway refused the password the Agent rendered"
echo "the gateway accepted the break-glass password from OpenBao"

step "The gateway's blog media keys reach only media/ in kionga-blog-media"
# objectstore-init created the user and proved its reach before the gateway
# started. Here the keys the running gateway actually holds are checked against
# the real store: they are the generated user's, not the root user's, and they
# can put, get and delete media/ objects in the blog bucket and nothing else. The
# keys travel in the environment of the engine command, never as an argument.
blog_keys="$("${ENGINE[@]}" inspect -f '{{json .Config.Env}}' "$container" | python3 -c '
import json, sys
env = dict(item.split("=", 1) for item in json.load(sys.stdin))
print(env["KIONGA_BLOG_MEDIA_S3_ACCESS_KEY"]); print(env["KIONGA_BLOG_MEDIA_S3_SECRET_KEY"])')" ||
  smoke_fail "could not read the gateway's blog media keys"
{ IFS= read -r blog_id; IFS= read -r blog_secret; } <<<"$blog_keys"
unset blog_keys
[[ "$blog_id" == "$(secret_from_file BLOG_MEDIA_OBJECTSTORE_ACCESS_KEY "$SECRET_STATE")" &&
   "$blog_secret" == "$(secret_from_file BLOG_MEDIA_OBJECTSTORE_SECRET_KEY "$SECRET_STATE")" ]] ||
  smoke_fail "the gateway's blog media keys are not the generated blog media user"
[[ "$blog_id" != "${OBJECTSTORE_ACCESS_KEY:-kionga-local-access}" ]] || smoke_fail "the gateway holds the object store's root access key"
AWS_ACCESS_KEY_ID="$blog_id" AWS_SECRET_ACCESS_KEY="$blog_secret" \
  compose run --rm --no-deps -T -e AWS_ACCESS_KEY_ID -e AWS_SECRET_ACCESS_KEY --entrypoint python objectstore-init - <<'PY' ||
import secrets

import boto3
from botocore.exceptions import ClientError

s3 = boto3.client("s3", endpoint_url="http://objectstore:9000", region_name="us-east-1")
# A new name each run, shaped like the gateway's keys: never an object the smoke did not write.
key = f"media/med-smoke{secrets.token_hex(8)}/480"
probe = f"smoke-{secrets.token_hex(8)}"
s3.put_object(Bucket="kionga-blog-media", Key=key, Body=b"smoke", ContentType="image/webp")
assert s3.get_object(Bucket="kionga-blog-media", Key=key)["Body"].read() == b"smoke"
s3.delete_object(Bucket="kionga-blog-media", Key=key)
print("the gateway's keys put, read and deleted", key)
refused = {
    "write kionga-models": lambda: s3.put_object(Bucket="kionga-models", Key=key, Body=b""),
    "list kionga-models": lambda: s3.list_objects_v2(Bucket="kionga-models", MaxKeys=1),
    "write kionga-artifacts": lambda: s3.put_object(Bucket="kionga-artifacts", Key=probe, Body=b""),
    "write outside media/": lambda: s3.put_object(Bucket="kionga-blog-media", Key=probe, Body=b""),
    "list kionga-blog-media": lambda: s3.list_objects_v2(Bucket="kionga-blog-media", MaxKeys=1),
}
for name, call in refused.items():
    try:
        call()
    except ClientError as error:
        assert error.response["Error"]["Code"] == "AccessDenied", (name, error.response["Error"]["Code"])
        print("refused:", name)
    else:
        raise SystemExit(f"the gateway's blog media keys can {name}")
PY
  smoke_fail "the gateway's blog media keys reach more or less than media/ in kionga-blog-media"
unset blog_id blog_secret

step "Rotating gateway/KIONGA_LOCAL_PASSWORD in OpenBao"
old_hash="$(file_hash gateway/KIONGA_LOCAL_PASSWORD)"
cp "$password" "$WORK/old-password"
bash "$ROOT/scripts/openbao-bootstrap.sh" seed --compose kionga --key-file "$KEY_FILE" \
  --rotate gateway/KIONGA_LOCAL_PASSWORD=hex:24
new_kv="$(kv_hash gateway KIONGA_LOCAL_PASSWORD)"
[[ "$new_kv" != "$old_hash" ]] || smoke_fail "the rotation wrote the same value"
started=$SECONDS deadline=$((SECONDS + 4 * KIONGA_OPENBAO_RENDER_SECONDS + 30))
until [[ "$(file_hash gateway/KIONGA_LOCAL_PASSWORD)" == "$new_kv" ]]; do
  ((SECONDS < deadline)) || smoke_fail "the Agent did not re-render the rotated value"
  sleep 1
done
echo "re-rendered $((SECONDS - started))s after the rotation (interval ${KIONGA_OPENBAO_RENDER_SECONDS}s)"
( umask 077; compose exec -T openbao-agent cat /run/kionga/secrets/gateway/KIONGA_LOCAL_PASSWORD >"$password" )
compose up --detach --no-build --no-deps --force-recreate gateway
wait_ready
[[ "$(login "$password")" == ok ]] || smoke_fail "the recreated gateway refused the rotated password"
[[ "$(login "$WORK/old-password")" == refused ]] || smoke_fail "the recreated gateway still accepts the old password"
echo "the recreated gateway takes the rotated value and refuses the old one"
rm -f "$password" "$WORK/old-password"

step "Snapshot to the host and restore"
# Raft caps one entry at 1 MiB: 26 values of 512 KiB random bytes (about 680 KiB
# of base64 each) make the snapshot larger than the 16 MiB /tmp tmpfs that
# `bao operator raft snapshot save /tmp/...` was limited by.
for i in $(seq 1 26); do
  bulk_write "smoke-bulk/$i" 524288 || smoke_fail "could not write filler $i"
done
snapshot="$WORK/openbao.snap"
bootstrap_cmd() { bash "$ROOT/scripts/openbao-bootstrap.sh" "$@" --compose kionga --key-file "$KEY_FILE"; }
bootstrap_cmd snapshot --snapshot-file "$snapshot" || smoke_fail "snapshot failed"
size="$(stat -c %s "$snapshot")"
[[ "$(stat -c %a "$snapshot")" == 600 ]] || smoke_fail "the snapshot is not mode 600"
((size > 16 * 1024 * 1024)) || smoke_fail "the snapshot is $size bytes; the filler should make it larger than 16 MiB"
[[ "$(head -c 2 "$snapshot" | od -An -tx1 | tr -d ' \n')" == 1f8b ]] || smoke_fail "the snapshot is not a gzip archive"
echo "snapshot of $size bytes streamed to the host (mode 600); it could not have fit the server's 16 MiB /tmp"
if bootstrap_cmd snapshot --snapshot-file "$snapshot" 2>/dev/null; then
  smoke_fail "snapshot overwrote an existing file"
fi
[[ "$(stat -c %s "$snapshot")" == "$size" ]] || smoke_fail "a refused snapshot changed the existing file"
before_restore="$(kv_hash gateway KIONGA_LOCAL_PASSWORD)"
bash "$ROOT/scripts/openbao-bootstrap.sh" seed --compose kionga --key-file "$KEY_FILE" \
  --rotate gateway/KIONGA_LOCAL_PASSWORD=hex:24
[[ "$(kv_hash gateway KIONGA_LOCAL_PASSWORD)" != "$before_restore" ]] || smoke_fail "the rotation wrote the same value"
if bootstrap_cmd restore --snapshot-file "$snapshot" 2>/dev/null; then
  smoke_fail "restore ran without --confirm-restore"
fi
bootstrap_cmd restore --snapshot-file "$snapshot" --confirm-restore || smoke_fail "restore failed"
bash "$ROOT/scripts/openbao-bootstrap.sh" status --compose kionga | grep -qx 'openbao initialized=true sealed=false' ||
  smoke_fail "OpenBao is not unsealed after the restore"
[[ "$(kv_hash gateway KIONGA_LOCAL_PASSWORD)" == "$before_restore" ]] || smoke_fail "restore did not bring back the value from the snapshot"
echo "restore refused without --confirm-restore, then brought back the value rotated after the snapshot"
rm -f "$snapshot"

step "compose-secrets smoke: ok"
