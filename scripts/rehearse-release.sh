#!/usr/bin/env bash
# For a fresh GitHub-hosted Kind runner only. Never target an operator cluster.
set -euo pipefail
umask 077
[[ ${GITHUB_ACTIONS:-} == true && ${RUNNER_ENVIRONMENT:-} == github-hosted ]]
[[ $(kind get clusters) == kionga-e2e && -s "$OUT/previous-operator" ]]
context=kind-kionga-e2e
[[ $(kubectl config current-context) == "$context" ]]
k=(kubectl --context "$context" -n kionga-system)
data=(kubectl --context "$context" -n kionga-data)
opts=(--kube-context "$context" --namespace kionga-system)
fixtures=kind/ci/rehearsal

# A consistent logical dump of the test database, restored into a new database.
# Compare the seeded rows byte-for-byte; do not overwrite any source table.
"${data[@]}" exec -i deployment/postgres -- psql -X -U kionga -v ON_ERROR_STOP=1 -d kionga <"$fixtures/seed-tenants.sql"
restore_start=$SECONDS
"${data[@]}" exec -i deployment/postgres -- bash -se <<'POSTGRES'
set -euo pipefail
umask 077
export PGUSER=kionga
psql -X -v ON_ERROR_STOP=1 -d kionga -c 'CREATE TABLE rehearsal_probe AS SELECT i, md5(random()::text) AS value FROM generate_series(1,128) AS i'
pg_dump -Fc -d kionga > /tmp/rehearsal.dump
createdb rehearsal_restore
pg_restore --exit-on-error --single-transaction -d rehearsal_restore /tmp/rehearsal.dump
rows() { psql -X -v ON_ERROR_STOP=1 -At -d "$1" -c 'SELECT * FROM rehearsal_probe ORDER BY i'; }
rows kionga >/tmp/source.rows
rows rehearsal_restore >/tmp/restored.rows
[[ $(wc -l </tmp/source.rows) == 128 ]]
cmp /tmp/source.rows /tmp/restored.rows
echo 'PASS PostgreSQL: full logical restore to rehearsal_restore; 128 matching probe rows'
POSTGRES
"${data[@]}" exec -i deployment/postgres -- psql -X -U kionga -v ON_ERROR_STOP=1 -d rehearsal_restore <"$fixtures/check-tenants.sql"
echo "PASS PostgreSQL dump, restore and tenant checks in $((SECONDS - restore_start))s" | tee -a "$GITHUB_STEP_SUMMARY"
"${data[@]}" exec -i deployment/mlflow -- python - <"$fixtures/objects.py"

# Password and hash never leave the runner and its isolated cluster.
openssl rand -hex 18 >"$OUT/dex-password"
python3 -c 'import bcrypt, sys; sys.stdout.buffer.write(bcrypt.hashpw(sys.stdin.buffer.read().strip(), bcrypt.gensalt()))' \
  <"$OUT/dex-password" >"$OUT/dex-hash"
"${k[@]}" create secret generic dex-user --from-file="hash=$OUT/dex-hash"
"${k[@]}" apply -f "$fixtures/dex.yaml"
"${k[@]}" rollout status deployment/dex --timeout=3m
"${k[@]}" port-forward service/dex 15556:5556 >"$OUT/dex-forward.log" 2>&1 &
forward=$!
trap 'kill "$forward" 2>/dev/null || true' EXIT
curl --retry 10 --retry-connrefused --cacert "$OUT/ca.crt" -fsS https://127.0.0.1:15556/.well-known/openid-configuration -o /dev/null
previous=$(<"$OUT/previous-operator")
current=$(yq -r '.images.operator' "$OUT/images.yaml")
[[ $previous != "$current" ]]
if [[ ${PUBLISHED_IMAGES:-false} == true ]]; then
  [[ $current == "$(yq -r '.images.operator' kind/ci/release/images.yaml)" ]]
  [[ $previous == "$(yq -r '.images.operator' kind/ci/release/previous.yaml)" ]]
else
  [[ $current == localhost:5001/*@sha256:* ]]
fi

accept() {
  local revision=$1 version=$2 operator=$3
  helm history kionga "${opts[@]}" -o json | jq -e --argjson rev "$revision" --arg chart "kionga-$version" \
    'last | .revision == $rev and .chart == $chart and .status == "deployed"'
  for name in gateway operator integration-worker feature-gateway storage-proxy trace-proxy; do
    "${k[@]}" rollout status "deployment/kionga-$name" --timeout=5m
    expected=$(yq -r ".images[\"$name\"]" "$OUT/images.yaml")
    if [[ $name == operator ]]; then expected=$operator; fi
    "${k[@]}" get pods -l "app.kubernetes.io/instance=kionga,app.kubernetes.io/component=$name" -o json | \
      jq -e --arg expected "$expected" '[.items[] | select(.metadata.deletionTimestamp == null)] |
        length >= 2 and all(.[]; .spec.containers[0].image == $expected and
          .status.containerStatuses[0].ready and (.status.containerStatuses[0].imageID | length > 0))'
    echo "revision $revision: $name $expected"
    "${k[@]}" get pods -l "app.kubernetes.io/instance=kionga,app.kubernetes.io/component=$name" -o json |
      jq -r '.items[] | select(.metadata.deletionTimestamp == null) | [.metadata.name, .status.containerStatuses[0].imageID] | @tsv'
  done
  curl --retry 6 --cacert "$OUT/ca.crt" -fsS https://kionga.127.0.0.1.sslip.io/api/v1/ready -o /dev/null
  python3 "$fixtures/sso.py" "$OUT"
  echo "PASS revision $revision chart $version operator $operator" | tee -a "$GITHUB_STEP_SUMMARY"
}
upgrade() {
  helm upgrade kionga "$OUT/kionga-0.2.3.tgz" "${opts[@]}" -f kind/ci/values.yaml -f "$OUT/images.yaml" \
    --set-file "secretStore.openbao.caBundle=$OUT/openbao-ca.crt" --wait --timeout 8m
}
accept 1 0.2.2 "$previous"
upgrade
accept 2 0.2.3 "$current"

helm rollback kionga 1 "${opts[@]}" --wait --timeout 8m
accept 3 0.2.2 "$previous"
"${data[@]}" exec deployment/postgres -- bash -ec '
  psql -X -U kionga -d kionga -v ON_ERROR_STOP=1 -At -c "SELECT * FROM rehearsal_probe ORDER BY i" >/tmp/rolled-back.rows
  cmp /tmp/restored.rows /tmp/rolled-back.rows'
echo 'PASS PostgreSQL: data unchanged after rollback'
upgrade
accept 4 0.2.3 "$current"
