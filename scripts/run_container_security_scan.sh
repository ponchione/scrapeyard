#!/usr/bin/env bash

set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT_DIR"

# The application image first, then each image the release runs beside it
# (Redis and the egress probe). Each gets the vulnerability gate; the
# application also gets the SBOM and the configuration scan.
IMAGE="${1:-scrapeyard:security-scan}"
DEPENDENCY_IMAGES=("${@:2}")
OUTPUT_DIR="${SCRAPEYARD_SECURITY_REPORT_DIR:-$ROOT_DIR/artifacts/container-security}"
# Findings accepted, each with its reason and an expiry, in the dependency
# images only: their fixes come with an upstream rebuild, not from here.
DEPENDENCY_EXCEPTIONS="$ROOT_DIR/security/trivy-dependency-exceptions.yaml"
SYFT_IMAGE="anchore/syft:v1.27.1@sha256:844ed6a928ef9396fac26d1de374e71dcaf80df14f05841670ed41619c5a718f"
TRIVY_IMAGE="aquasec/trivy:0.65.0@sha256:a22415a38938a56c379387a8163fcb0ce38b10ace73e593475d3658d578b2436"

if [[ "${1:-}" == "--print-scanner-images" ]]; then
  printf '%s\n%s\n' "$SYFT_IMAGE" "$TRIVY_IMAGE"
  exit 0
fi

for command in docker mkdir python3; do
  command -v "$command" >/dev/null 2>&1 || {
    echo "container security scan: $command is required" >&2
    exit 2
  }
done
for image in "$IMAGE" "${DEPENDENCY_IMAGES[@]}"; do
  docker image inspect "$image" >/dev/null 2>&1 || {
    echo "container security scan: image not found: $image" >&2
    exit 2
  }
done

mkdir -p "$OUTPUT_DIR"
OUTPUT_DIR="$(cd "$OUTPUT_DIR" && pwd)"
# One vulnerability database for every scan of this run: it is downloaded
# once instead of once per image, and every image is judged against the same
# data. The volume lives only as long as this run.
TRIVY_CACHE="$(docker volume create)"
trap 'docker volume rm --force "$TRIVY_CACHE" >/dev/null 2>&1 || true' EXIT

# Generate the CycloneDX SBOM concurrently while Trivy warms its DB on tiny
# dependency images and inspects repo config, then scan the app image itself.
docker run --rm \
  -v /var/run/docker.sock:/var/run/docker.sock:ro \
  -v "$OUTPUT_DIR:/out" \
  "$SYFT_IMAGE" \
  "docker:$IMAGE" -o cyclonedx-json=/out/sbom.cdx.json &
syft_pid=$!

# scan_vulnerabilities IMAGE REPORT [EXCEPTIONS]
scan_vulnerabilities() {
  local image=$1 report=$2 exceptions=${3:-}
  local mounts=(
    -v /var/run/docker.sock:/var/run/docker.sock:ro
    -v "$OUTPUT_DIR:/out"
    -v "$TRIVY_CACHE:/tmp/trivy-cache"
  )
  local options=()
  if [[ -n $exceptions ]]; then
    mounts+=(-v "$exceptions:/exceptions.yaml:ro")
    options+=(--ignorefile /exceptions.yaml)
  fi
  docker run --rm "${mounts[@]}" \
    "$TRIVY_IMAGE" image \
    --cache-dir /tmp/trivy-cache \
    --scanners vuln \
    --ignore-unfixed \
    --severity HIGH,CRITICAL \
    --format json \
    --output "/out/$report" \
    --exit-code 1 \
    "${options[@]}" \
    "$image"
}

scan_status=0
index=0
for image in "${DEPENDENCY_IMAGES[@]}"; do
  index=$((index + 1))
  scan_vulnerabilities "$image" "vulnerabilities-dependency-$index.json" "$DEPENDENCY_EXCEPTIONS" || scan_status=1
done

docker run --rm \
  -v "$ROOT_DIR:/workspace:ro" \
  -v "$OUTPUT_DIR:/out" \
  -v "$TRIVY_CACHE:/tmp/trivy-cache" \
  "$TRIVY_IMAGE" config \
  --cache-dir /tmp/trivy-cache \
  --severity HIGH,CRITICAL \
  --format json \
  --output /out/configuration.json \
  --exit-code 1 \
  /workspace || scan_status=1

scan_vulnerabilities "$IMAGE" vulnerabilities.json || scan_status=1

wait "$syft_pid" || scan_status=1
if [[ "$scan_status" -ne 0 ]]; then
  exit "$scan_status"
fi

python3 - "$OUTPUT_DIR/sbom.cdx.json" <<'PY'
import json
import sys

payload = json.load(open(sys.argv[1], encoding="utf-8"))
components = payload.get("components", [])
if not components:
    raise SystemExit("generated SBOM contains no components")
print(f"SBOM components: {len(components)}")
PY

echo "Container SBOM, vulnerability scan of ${#DEPENDENCY_IMAGES[@]} dependency image(s) as well, and configuration scan passed: $OUTPUT_DIR"
