#!/usr/bin/env bash
# Starts a releve image the way docker-compose.yaml does — read-only root, no
# capabilities, no privilege escalation — then asks /healthz. Shared by
# `make image`, CI and the release rehearsal so they cannot drift.
#
#   scripts/smoke-image.sh                 # image releve:local
#   SMOKE_IMAGE=releve:ci scripts/smoke-image.sh
#   SMOKE_PORT=18080 scripts/smoke-image.sh
set -euo pipefail

image="${SMOKE_IMAGE:-releve:local}"
port="${SMOKE_PORT:-8080}"
name="${SMOKE_NAME:-releve-smoke-$$}"
work="$(mktemp -d)"

cleanup() {
  status=$?
  if [[ "$status" -ne 0 ]]; then
    echo "The image failed its smoke test. Its log:" >&2
    docker logs "$name" >&2 || true
  fi
  docker rm --force "$name" >/dev/null 2>&1 || true
  rm -rf "$work"
  exit "$status"
}
trap cleanup EXIT

cat > "$work/config.yaml" <<'YAML'
gateway:
  token: not-a-real-token
  base_url: https://127.0.0.1:9
usage_points:
  - id: "01234567890123"
sync:
  rte_signals: false
YAML
chmod 644 "$work/config.yaml"

docker run --detach --name "$name" \
  --read-only --cap-drop ALL --security-opt no-new-privileges:true \
  --tmpfs /tmp:size=16m,mode=1777 \
  --publish "127.0.0.1:${port}:8080" \
  --volume "$work/config.yaml:/home/app/config.yaml:ro" \
  "$image" >/dev/null

for _ in $(seq 30); do
  if curl --silent --fail "http://127.0.0.1:${port}/healthz" >/dev/null; then
    break
  fi
  sleep 2
done
curl --silent --fail "http://127.0.0.1:${port}/healthz" >/dev/null

restarts="$(docker inspect --format '{{.RestartCount}}' "$name")"
if [[ "$restarts" != "0" ]]; then
  echo "Container restarted ${restarts} time(s); expected 0." >&2
  exit 1
fi

uid="$(docker inspect --format '{{.Config.User}}' "$name")"
if [[ "$uid" != "1000:1000" ]]; then
  echo "Container user is ${uid:-root}; expected 1000:1000." >&2
  exit 1
fi

# releve runs from its own environment. pip is never used there and would be one
# more thing to patch: it vendors urllib3, msgpack and setuptools' pkg_resources.
if docker run --rm --entrypoint /usr/local/bin/python3 "$image" -c 'import pip' >/dev/null 2>&1; then
  echo "The image ships pip; expected none." >&2
  exit 1
fi

echo "✔ healthy (uid 1000, read-only root, no capabilities, never restarted, no pip)"
