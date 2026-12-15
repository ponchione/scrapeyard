#!/usr/bin/env bash

set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT_DIR"

usage() {
  cat <<'EOF'
Usage: ./scripts/run_container_browser_smoke.sh [--no-cache | --no-build]

Build the production image and exercise basic, dynamic, dynamic-stealth, and
stealthy fetchers against an isolated local fixture. Use --no-cache for the
required cold-cache build, --no-build when the image is already tagged for
SCRAPEYARD_SMOKE_PROJECT, or omit both for a local warm-cache run.

Configuration:
  SCRAPEYARD_SMOKE_PROJECT        Compose project (default: scrapeyard-container-smoke)
  SCRAPEYARD_SMOKE_API_PORT       loopback API port (default: 18420)
  SCRAPEYARD_SMOKE_FIXTURE_PORT   loopback fixture-control port (default: 18080)
  SCRAPEYARD_SMOKE_BUILD_TIMEOUT  build timeout seconds (default: 2400)
  SCRAPEYARD_SMOKE_START_TIMEOUT  health timeout seconds (default: 180)
  SCRAPEYARD_SMOKE_JOB_TIMEOUT    per-job timeout seconds (default: 120)
  SCRAPEYARD_SMOKE_DIAGNOSTICS_DIR focused artifact directory
EOF
}

BUILD=1
NO_CACHE=0
case "${1:-}" in
  "") ;;
  --no-cache) NO_CACHE=1 ;;
  --no-build) BUILD=0 ;;
  -h|--help) usage; exit 0 ;;
  *) echo "Unknown argument: $1" >&2; usage >&2; exit 2 ;;
esac
if (($# > 1)); then
  echo "Only one optional argument is supported" >&2
  exit 2
fi

PROJECT="${SCRAPEYARD_SMOKE_PROJECT:-scrapeyard-container-smoke}"
API_PORT="${SCRAPEYARD_SMOKE_API_PORT:-18420}"
FIXTURE_PORT="${SCRAPEYARD_SMOKE_FIXTURE_PORT:-18080}"
BUILD_TIMEOUT="${SCRAPEYARD_SMOKE_BUILD_TIMEOUT:-2400}"
START_TIMEOUT="${SCRAPEYARD_SMOKE_START_TIMEOUT:-180}"
JOB_TIMEOUT="${SCRAPEYARD_SMOKE_JOB_TIMEOUT:-120}"
DIAGNOSTICS_DIR="${SCRAPEYARD_SMOKE_DIAGNOSTICS_DIR:-$ROOT_DIR/artifacts/container-browser-smoke}"
COMPOSE_ARGS=(-p "$PROJECT" -f docker-compose.yml -f docker-compose.smoke.yml)
TOTAL_STARTED_AT=$SECONDS
CREDENTIAL_DIR=""
CLEANUP_COMPLETE=0
EGRESS_POLICY_ACTIVE=0
APPARMOR_PROFILE_ACTIVE=0
CONTROL_PROFILE="scrapeyard-smoke-control"
CONTROL_PROFILE_FILE=""
CONTROL_PROFILE_ACTIVE=0
HOST_LISTENER_PID=""
POLICY_MODE=""
SCRAPEYARD_EGRESS_INTERFACE=""
SCRAPEYARD_EGRESS_POLICY_ID="smoke"
export SCRAPEYARD_EGRESS_INTERFACE SCRAPEYARD_EGRESS_POLICY_ID

fail() {
  echo "container/browser smoke: $*" >&2
  exit 2
}

validate_integer() {
  local label=$1 value=$2 minimum=$3 maximum=$4
  [[ "$value" =~ ^[0-9]+$ ]] || fail "$label must be an integer"
  ((value >= minimum && value <= maximum)) || fail "$label must be between $minimum and $maximum"
}

for command in docker python3 curl timeout mktemp od ip; do
  command -v "$command" >/dev/null 2>&1 || fail "$command is required"
done
docker compose version >/dev/null 2>&1 || fail "Docker Compose v2 is required"
docker info >/dev/null 2>&1 || fail "the Docker daemon is unavailable"
[[ "$PROJECT" =~ ^[a-z0-9][a-z0-9_-]{0,62}$ ]] || \
  fail "SCRAPEYARD_SMOKE_PROJECT must be a lowercase Compose-safe name (max 63 characters)"
validate_integer SCRAPEYARD_SMOKE_API_PORT "$API_PORT" 1 65535
validate_integer SCRAPEYARD_SMOKE_FIXTURE_PORT "$FIXTURE_PORT" 1 65535
validate_integer SCRAPEYARD_SMOKE_BUILD_TIMEOUT "$BUILD_TIMEOUT" 60 7200
validate_integer SCRAPEYARD_SMOKE_START_TIMEOUT "$START_TIMEOUT" 10 600
validate_integer SCRAPEYARD_SMOKE_JOB_TIMEOUT "$JOB_TIMEOUT" 10 600
[[ "$API_PORT" != "$FIXTURE_PORT" ]] || fail "API and fixture ports must differ"

port_is_open() {
  (exec 3<>"/dev/tcp/127.0.0.1/$1") >/dev/null 2>&1
}
port_is_open "$API_PORT" && fail "port $API_PORT is already in use"
port_is_open "$FIXTURE_PORT" && fail "port $FIXTURE_PORT is already in use"

if [[ -e "$DIAGNOSTICS_DIR" && ! -d "$DIAGNOSTICS_DIR" ]]; then
  fail "diagnostics path exists and is not a directory: $DIAGNOSTICS_DIR"
fi
rm -rf -- "$DIAGNOSTICS_DIR"
mkdir -p "$DIAGNOSTICS_DIR"

CREDENTIAL_DIR="$(mktemp -d "${TMPDIR:-/tmp}/scrapeyard-smoke-credentials.XXXXXX")"
chmod 700 "$CREDENTIAL_DIR"
API_KEY_FILE="$CREDENTIAL_DIR/api-key"
printf 'item14-smoke-%s\n' "$(od -An -N24 -tx1 /dev/urandom | tr -d ' \n')" > "$API_KEY_FILE"
chmod 600 "$API_KEY_FILE"
API_KEY="$(<"$API_KEY_FILE")"
printf -v SCRAPEYARD_API_CREDENTIALS \
  '{"item14-smoke":{"secret":"%s","scopes":["submit","read","schedule-admin","delete","health-detail"]}}' \
  "$API_KEY"
export SCRAPEYARD_API_CREDENTIALS
ENCRYPTION_KEY="$(head -c 32 /dev/urandom | base64 | tr -d '\n')"
printf -v SCRAPEYARD_ENCRYPTION_KEYS '{"item20-smoke":"%s"}' "$ENCRYPTION_KEY"
export SCRAPEYARD_ENCRYPTION_KEYS
export SCRAPEYARD_ENCRYPTION_ACTIVE_KEY_ID="item20-smoke"
export SCRAPEYARD_SMOKE_API_PORT="$API_PORT"
export SCRAPEYARD_SMOKE_FIXTURE_PORT="$FIXTURE_PORT"
export SCRAPEYARD_BIND_ADDRESS="127.0.0.1"
export SCRAPEYARD_PORT="$API_PORT"

compose() {
  docker compose "${COMPOSE_ARGS[@]}" "$@"
}

run_egress_policy() {
  local action=$1
  case "$POLICY_MODE" in
    root) security/install-docker-egress-policy.sh "$action" ;;
    sudo) sudo -n env \
      SCRAPEYARD_EGRESS_INTERFACE="$SCRAPEYARD_EGRESS_INTERFACE" \
      SCRAPEYARD_EGRESS_POLICY_ID="$SCRAPEYARD_EGRESS_POLICY_ID" \
      security/install-docker-egress-policy.sh "$action" ;;
    container)
      # Stands in for the host, whose python3 is 3.12 like this image's.
      docker run --rm --network host --cap-add NET_ADMIN --cap-add NET_RAW \
        -e SCRAPEYARD_EGRESS_INTERFACE -e SCRAPEYARD_EGRESS_POLICY_ID \
        -v "$ROOT_DIR:/repo:ro" \
        python:3.12.15-slim-bookworm@sha256:34386ef0cb081344d7ec1c103ba398e6e9f64e9ab3a1509accc92a4e24a07258 \
        sh -c 'apt-get update >/dev/null && apt-get install -y --no-install-recommends iptables >/dev/null && /repo/security/install-docker-egress-policy.sh "$1"' \
        _ "$action"
      ;;
    *) fail "egress policy runner was not selected" ;;
  esac
}

run_apparmor_profile() {
  local action=$1
  case "$POLICY_MODE" in
    root) security/install-chromium-apparmor-profile.sh "$action" ;;
    sudo) sudo -n security/install-chromium-apparmor-profile.sh "$action" ;;
    container)
      docker run --rm --privileged --security-opt apparmor=unconfined \
        -v /sys/kernel/security:/sys/kernel/security \
        -v "$ROOT_DIR:/repo:ro" \
        ubuntu:24.04@sha256:4fbb8e6a8395de5a7550b33509421a2bafbc0aab6c06ba2cef9ebffbc7092d90 \
        sh -c 'apt-get update >/dev/null && DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends apparmor >/dev/null && /repo/security/install-chromium-apparmor-profile.sh "$1"' \
        _ "$action"
      ;;
    *) fail "privileged policy runner was not selected" ;;
  esac
}

# Loads or removes the control profile: the application's own, without the
# lines the confinement check rests on. It never confines the application.
run_control_profile() {
  local action=$1
  case "$POLICY_MODE" in
    root) apparmor_parser "$action" "$CONTROL_PROFILE_FILE" ;;
    sudo) sudo -n apparmor_parser "$action" "$CONTROL_PROFILE_FILE" ;;
    container)
      docker run --rm --privileged --security-opt apparmor=unconfined \
        -v /sys/kernel/security:/sys/kernel/security \
        -v "$CONTROL_PROFILE_FILE:/control-profile:ro" \
        ubuntu:24.04@sha256:4fbb8e6a8395de5a7550b33509421a2bafbc0aab6c06ba2cef9ebffbc7092d90 \
        sh -c 'apt-get update >/dev/null && DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends apparmor >/dev/null && apparmor_parser "$1" /control-profile' \
        _ "$action"
      ;;
    *) fail "privileged policy runner was not selected" ;;
  esac
}

apparmor_profile_loaded() {
  docker run --rm --privileged --security-opt apparmor=unconfined \
    -v /sys/kernel/security:/sys/kernel/security:ro \
    ubuntu:24.04@sha256:4fbb8e6a8395de5a7550b33509421a2bafbc0aab6c06ba2cef9ebffbc7092d90 \
    grep -q '^scrapeyard-chromium ' /sys/kernel/security/apparmor/profiles
}

capture_diagnostics() {
  set +e
  mkdir -p "$DIAGNOSTICS_DIR"
  compose ps -a > "$DIAGNOSTICS_DIR/compose-ps.txt" 2>&1
  compose logs --no-color --timestamps > "$DIAGNOSTICS_DIR/service-logs.txt" 2>&1
  curl --silent --show-error --max-time 5 \
    "http://127.0.0.1:$API_PORT/health" > "$DIAGNOSTICS_DIR/health-at-failure.json" 2>&1
  curl --silent --show-error --max-time 5 \
    "http://127.0.0.1:$FIXTURE_PORT/__stats" > "$DIAGNOSTICS_DIR/fixture-stats-at-failure.json" 2>&1
  if compose ps -q scrapeyard >/dev/null 2>&1; then
    compose cp scrapeyard:/data/results/item14-smoke \
      "$DIAGNOSTICS_DIR/result-artifacts" >/dev/null 2>&1
  fi
  set -e
}

cleanup_resources() {
  set +e
  if ((EGRESS_POLICY_ACTIVE == 1)); then
    run_egress_policy remove >/dev/null 2>&1
    EGRESS_POLICY_ACTIVE=0
  fi
  timeout 90 docker compose "${COMPOSE_ARGS[@]}" down -v --remove-orphans >/dev/null 2>&1
  if ((CONTROL_PROFILE_ACTIVE == 1)); then
    run_control_profile --remove >/dev/null 2>&1 || \
      echo "container/browser smoke: the control AppArmor profile $CONTROL_PROFILE could not be removed; remove it with: echo 'profile \"$CONTROL_PROFILE\" {}' | sudo apparmor_parser --remove" >&2
    CONTROL_PROFILE_ACTIVE=0
  fi
  if ((APPARMOR_PROFILE_ACTIVE == 1)); then
    run_apparmor_profile remove >/dev/null 2>&1
    APPARMOR_PROFILE_ACTIVE=0
  fi
  set -e
  CLEANUP_COMPLETE=1
}

on_exit() {
  local status=$?
  trap - EXIT INT TERM HUP
  [[ -z "$HOST_LISTENER_PID" ]] || kill "$HOST_LISTENER_PID" >/dev/null 2>&1 || true
  if ((status != 0)); then
    echo "Smoke lane failed; retaining focused diagnostics in $DIAGNOSTICS_DIR" >&2
    capture_diagnostics
  fi
  if ((CLEANUP_COMPLETE == 0)); then
    cleanup_resources
  fi
  if [[ -n "$CREDENTIAL_DIR" ]]; then
    rm -rf -- "$CREDENTIAL_DIR"
  fi
  unset SCRAPEYARD_API_CREDENTIALS
  unset SCRAPEYARD_ENCRYPTION_KEYS SCRAPEYARD_ENCRYPTION_ACTIVE_KEY_ID
  unset SCRAPEYARD_BIND_ADDRESS SCRAPEYARD_PORT
  exit "$status"
}

trap on_exit EXIT
trap 'exit 130' INT TERM HUP

assert_no_project_resources() {
  local kind ids
  for kind in container network volume; do
    case "$kind" in
      container) ids="$(docker ps -aq --filter "label=com.docker.compose.project=$PROJECT")" ;;
      network) ids="$(docker network ls -q --filter "label=com.docker.compose.project=$PROJECT")" ;;
      volume) ids="$(docker volume ls -q --filter "label=com.docker.compose.project=$PROJECT")" ;;
    esac
    [[ -z "$ids" ]] || fail "cleanup left Item 14 $kind resources: $ids"
  done
}

assert_no_project_resources

BUILD_DURATION=0
if ((BUILD == 1)); then
  BUILD_ARGS=(build scrapeyard)
  if ((NO_CACHE == 1)); then
    BUILD_ARGS=(build --no-cache scrapeyard)
  fi
  BUILD_STARTED_AT=$SECONDS
  echo "Building the production Dockerfile (no_cache=$NO_CACHE)..."
  timeout "$BUILD_TIMEOUT" docker compose "${COMPOSE_ARGS[@]}" "${BUILD_ARGS[@]}"
  BUILD_DURATION=$((SECONDS - BUILD_STARTED_AT))
else
  docker image inspect "$PROJECT-scrapeyard" >/dev/null 2>&1 || \
    fail "--no-build requires existing image $PROJECT-scrapeyard"
fi

# Find the image by the name Compose gives a built service. Compose 2.38 on
# the GitHub runner builds through Bake and left the com.docker.compose labels
# off the image, so a label filter found nothing (2026-10-10).
IMAGE_ID="$(docker image inspect --format '{{.Id}}' "$PROJECT-scrapeyard" 2>/dev/null || true)"
[[ -n "$IMAGE_ID" ]] || fail "Compose did not produce the image $PROJECT-scrapeyard"
IMAGE_SIZE="$(docker image inspect --format '{{.Size}}' "$IMAGE_ID")"
while IFS='=' read -r label expected; do
  actual="$(docker image inspect --format "{{index .Config.Labels \"$label\"}}" "$IMAGE_ID")"
  [[ "$actual" == "$expected" ]] || fail "image label $label expected $expected, got $actual"
done <<'EOF'
org.scrapeyard.browser.playwright.version=1.62.0
org.scrapeyard.browser.playwright.chromium-revision=1234
org.scrapeyard.browser.rebrowser-playwright.version=1.64.101
org.scrapeyard.browser.rebrowser-playwright.chromium-revision=1248
org.scrapeyard.browser.camoufox-package.version=0.5.8
org.scrapeyard.browser.camoufox.version=156.0.1
org.scrapeyard.browser.camoufox.release=beta.36
org.scrapeyard.browser.camoufox.sha256=72637885ee67c93466ad377831c647192f8f08fb5c6fd9279de1320b49dd2b53
org.scrapeyard.browser.ubo.version=1.72.2
org.scrapeyard.browser.ubo.sha256=40c315b0da7871868155ecfae7a50a58dfa0920aebd865e008214986f1b7c578
org.scrapeyard.browser.driver-node.version=24.22.1
org.scrapeyard.browser.driver-node.sha256=eb6728e77c576a35162c122c45ccadf224d89ff00abc8dae46cc2897c6002d7c
org.opencontainers.image.base.digest=sha256:48b13b003dda20b16f9442b8475aa05fe21bf6579a8c881db92ffb4d8fd20f83
EOF

if ((EUID == 0)); then
  POLICY_MODE=root
elif command -v sudo >/dev/null 2>&1 && sudo -n true >/dev/null 2>&1; then
  POLICY_MODE=sudo
else
  POLICY_MODE=container
fi
if ! apparmor_profile_loaded; then
  APPARMOR_PROFILE_ACTIVE=1
fi
run_apparmor_profile install

echo "Starting controlled dependencies before the application..."
timeout 120 docker compose "${COMPOSE_ARGS[@]}" up -d --no-build \
  egress-probe redis fixture
NETWORK_ID="$(docker network inspect --format '{{.Id}}' "${PROJECT}_backend")"
[[ "$NETWORK_ID" =~ ^[a-f0-9]{12,}$ ]] || fail "could not resolve the Compose backend bridge"
SCRAPEYARD_EGRESS_INTERFACE="br-${NETWORK_ID:0:12}"
export SCRAPEYARD_EGRESS_INTERFACE

run_egress_policy install
EGRESS_POLICY_ACTIVE=1

echo "Starting Scrapeyard after the connected-IP policy is installed..."
timeout 120 docker compose "${COMPOSE_ARGS[@]}" up -d --no-build scrapeyard peer
HEALTH_DEADLINE=$((SECONDS + START_TIMEOUT))
until curl --silent --fail --max-time 5 "http://127.0.0.1:$API_PORT/health" \
  > "$DIAGNOSTICS_DIR/health.json" 2>/dev/null; do
  ((SECONDS < HEALTH_DEADLINE)) || fail "Scrapeyard did not become healthy within ${START_TIMEOUT}s"
  sleep 0.5
done

PORT_BINDING="$(docker port "$(compose ps -q scrapeyard)" 8420/tcp)"
[[ "$PORT_BINDING" == "127.0.0.1:$API_PORT" ]] || \
  fail "smoke ingress is not loopback-only: $PORT_BINDING"
compose exec -T peer python -c \
  "import urllib.request; assert urllib.request.urlopen('http://scrapeyard:8420/health/live', timeout=3).status == 200"

# Only the policy's REJECT refuses the connection (curl exit 7). Without it
# Docker's isolation of the internal network drops it (a timeout), a runner's
# metadata service answers, and a name that does not resolve fails as well.
for target in 'http://fixture.private.test:8080/protected?case=network-layer' \
  'http://169.254.169.254/latest/meta-data/'; do
  refused=0
  compose exec -T scrapeyard curl --silent --show-error --output /dev/null --max-time 2 \
    "$target" || refused=$?
  ((refused == 7)) || fail "network policy did not refuse $target (curl exit $refused)"
done

# The host's own addresses are input to the host, not forwarded traffic, so
# the DOCKER-USER policy alone never sees a connection to them. A listener on
# every host address stands in for whatever a production host listens on.
HOST_PROBE_PORT=18999
port_is_open "$HOST_PROBE_PORT" && fail "port $HOST_PROBE_PORT is already in use"
python3 -c '
import socket, sys
server = socket.create_server(("0.0.0.0", int(sys.argv[1])))
while True:
    server.accept()[0].close()
' "$HOST_PROBE_PORT" &
HOST_LISTENER_PID=$!
BRIDGE_GATEWAY="$(docker inspect --format \
  "{{(index .NetworkSettings.Networks \"${PROJECT}_backend\").Gateway}}" "$(compose ps -q scrapeyard)")"
HOST_ADDRESS="$(ip -4 route get 1.1.1.1 | sed -n 's/.* src \([0-9.]*\).*/\1/p')"
[[ -n "$BRIDGE_GATEWAY" && -n "$HOST_ADDRESS" ]] || fail "could not find the host's addresses"
LISTENER_DEADLINE=$((SECONDS + 10))
until (exec 3<>"/dev/tcp/$BRIDGE_GATEWAY/$HOST_PROBE_PORT") >/dev/null 2>&1; do
  ((SECONDS < LISTENER_DEADLINE)) || fail "the host probe listener did not start"
  sleep 0.2
done
# A neighbour on the same bridge that the policy does not name must get
# through, or a refusal below would prove nothing about the policy.
compose exec -T peer python -c \
  'import socket, sys; socket.create_connection((sys.argv[1], int(sys.argv[2])), 3).close()' \
  "$BRIDGE_GATEWAY" "$HOST_PROBE_PORT" || \
  fail "the host probe listener is not reachable from the deployment bridge"
for address in "$BRIDGE_GATEWAY" "$HOST_ADDRESS"; do
  if compose exec -T scrapeyard python -c \
    'import socket, sys; socket.create_connection((sys.argv[1], int(sys.argv[2])), 3).close()' \
    "$address" "$HOST_PROBE_PORT" >/dev/null 2>&1; then
    fail "network policy let the application reach the host's own address $address"
  fi
done
kill "$HOST_LISTENER_PID" >/dev/null 2>&1 || true
HOST_LISTENER_PID=""

python3 tests/smoke/verify_api.py \
  --api-url "http://127.0.0.1:$API_PORT" \
  --fixture-url "http://127.0.0.1:$FIXTURE_PORT" \
  --api-key-file "$API_KEY_FILE" \
  --diagnostics-dir "$DIAGNOSTICS_DIR/payloads" \
  --job-timeout "$JOB_TIMEOUT"

compose exec -T --user scrapeyard scrapeyard python - \
  < tests/smoke/verify_runtime.py > "$DIAGNOSTICS_DIR/runtime-contract.json"

compose exec -T --user scrapeyard scrapeyard python - \
  < tests/smoke/verify_fetch_sessions.py > "$DIAGNOSTICS_DIR/fetch-session-contract.jsonl"

# What the confinement has to refuse, tried from inside the application's
# container.
compose exec -T --user scrapeyard scrapeyard python - \
  < tests/smoke/verify_confinement.py > "$DIAGNOSTICS_DIR/confinement.json"

# The same attempts in a container of the same image under the same seccomp
# profile, and under a copy of the AppArmor profile without the lines that
# check rests on. There they have to succeed: a refusal that would also come
# without those lines proves nothing about them.
CONTROL_PROFILE_FILE="$CREDENTIAL_DIR/control-profile"
sed -e "s/\"scrapeyard-chromium\"/\"$CONTROL_PROFILE\"/g" \
  -e '/^  deny network \(alg\|vsock\|packet\),$/d' \
  -e '/^  deny capability net_\(admin\|raw\),$/d' \
  security/apparmor/scrapeyard-chromium > "$CONTROL_PROFILE_FILE"
# Loaded under the application's name it would replace the application's
# profile on this host.
grep -q "^profile \"$CONTROL_PROFILE\" " "$CONTROL_PROFILE_FILE" && \
  ! grep -q '"scrapeyard-chromium"' "$CONTROL_PROFILE_FILE" || \
  fail "the control profile did not take its own name"
CONTROL_PROFILE_ACTIVE=1
run_control_profile --replace
docker run --rm -i --network none --read-only --user 10001:10001 \
  --cap-drop ALL --cap-add SYS_CHROOT \
  --security-opt no-new-privileges:true \
  --security-opt "apparmor=$CONTROL_PROFILE" \
  --security-opt seccomp=security/seccomp/chromium.json \
  --entrypoint python "$IMAGE_ID" - --control \
  < tests/smoke/verify_confinement.py > "$DIAGNOSTICS_DIR/confinement-control.json"
run_control_profile --remove
CONTROL_PROFILE_ACTIVE=0

# Retrieve only the focused smoke project's bounded results/screenshots, never
# the SQLite databases, profiles, credentials, or the complete /data tree.
RETRIEVED_DIR="$(mktemp -d "${TMPDIR:-/tmp}/scrapeyard-smoke-results.XXXXXX")"
compose cp scrapeyard:/data/results/item14-smoke "$RETRIEVED_DIR/item14-smoke" >/dev/null
python3 - "$RETRIEVED_DIR/item14-smoke" <<'PY'
import sys
from pathlib import Path

root = Path(sys.argv[1])
screenshots = list(root.rglob("*.png"))
assert len(screenshots) >= 4, f"expected at least four retrieved screenshots, found {len(screenshots)}"
assert all(path.read_bytes()[:8] == b"\x89PNG\r\n\x1a\n" for path in screenshots)
print(f"retrieved and validated {len(screenshots)} screenshots")
PY
rm -rf -- "$RETRIEVED_DIR"

compose ps -a > "$DIAGNOSTICS_DIR/compose-ps-before-shutdown.txt"
docker stats --no-stream --format '{{json .}}' \
  "$(compose ps -q scrapeyard)" "$(compose ps -q redis)" "$(compose ps -q fixture)" \
  > "$DIAGNOSTICS_DIR/container-stats.jsonl"

echo "Requesting graceful Scrapeyard shutdown..."
timeout 60 docker compose "${COMPOSE_ARGS[@]}" stop -t 40 scrapeyard
SCRAPEYARD_CONTAINER="$(compose ps -aq scrapeyard)"
EXIT_CODE="$(docker inspect --format '{{.State.ExitCode}}' "$SCRAPEYARD_CONTAINER")"
compose logs --no-color scrapeyard > "$DIAGNOSTICS_DIR/scrapeyard-shutdown.log" 2>&1
grep -Eq 'Application shutdown complete|Finished server process' \
  "$DIAGNOSTICS_DIR/scrapeyard-shutdown.log" || fail "Uvicorn graceful-shutdown marker is missing"
[[ "$EXIT_CODE" == "0" || "$EXIT_CODE" == "143" ]] || \
  fail "Scrapeyard exited with unexpected status $EXIT_CODE"

TOTAL_DURATION=$((SECONDS - TOTAL_STARTED_AT))
cat > "$DIAGNOSTICS_DIR/timings.txt" <<EOF
no_cache=$NO_CACHE
build_seconds=$BUILD_DURATION
total_seconds=$TOTAL_DURATION
image_bytes=$IMAGE_SIZE
EOF

cleanup_resources
assert_no_project_resources
rm -rf -- "$CREDENTIAL_DIR"
CREDENTIAL_DIR=""
unset SCRAPEYARD_API_CREDENTIALS
unset SCRAPEYARD_ENCRYPTION_KEYS SCRAPEYARD_ENCRYPTION_ACTIVE_KEY_ID
unset SCRAPEYARD_BIND_ADDRESS SCRAPEYARD_PORT
trap - EXIT INT TERM HUP

echo "Container/browser smoke passed."
echo "Build: ${BUILD_DURATION}s; total: ${TOTAL_DURATION}s; image: ${IMAGE_SIZE} bytes."
echo "Focused diagnostics: $DIAGNOSTICS_DIR"
