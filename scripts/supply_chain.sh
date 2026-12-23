#!/usr/bin/env bash
# MVP-032e: SBOM (Syft, CycloneDX JSON), advisory scan (Grype) and license/manifest evidence for the
# images this project builds and runs, plus the external pinned gateway and PostgreSQL images.
#
# Usage: scripts/supply_chain.sh [--out DIR]
#   --out DIR  committed summaries (default: docs/supply-chain/)
#   Raw heavy outputs (image tarballs, full SBOMs, Grype JSON, Grype DB) go to
#   .ci-logs/supply-chain-<UTC timestamp>/ and are not committed.
#
# Requires dkms/api:dev, dkms/s3dev:dev, dkms/worker:dev and dkms/embedder:dev to be built already
# (this script never builds). Exit codes: 0 success, 1 a step failed, 2 a required image or docker is missing.
#
# Scanning runs Syft and Grype as hardened containers on `docker save` tarballs mounted read-only.
# The Docker socket is never mounted. Only the Grype vulnerability DB download uses the network.
set -euo pipefail

# Pinned tool images (digest pins). Tags at pin time: syft v1.57.0, grype v0.121.2.
SYFT_IMAGE="ghcr.io/anchore/syft@sha256:3c70e6d5979364cefdc22b51617a78fd264574d3bd6b4f84a351204147025e2a"
GRYPE_IMAGE="ghcr.io/anchore/grype@sha256:6a36234da13f9faa327306ac0b3dab3405cfa2b4eb20c8f904125a8707863913"

REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$REPO"

OUT_DIR="$REPO/docs/supply-chain"
usage() {
  echo "usage: scripts/supply_chain.sh [--out DIR]" >&2
}
while [[ $# -gt 0 ]]; do
  case "$1" in
    --out)
      [[ $# -ge 2 ]] || { usage; exit 2; }
      OUT_DIR="$2"
      shift 2
      ;;
    -h | --help)
      usage
      exit 0
      ;;
    *)
      usage
      exit 2
      ;;
  esac
done
mkdir -p "$OUT_DIR"
OUT_DIR="$(cd "$OUT_DIR" && pwd)"

command -v docker >/dev/null 2>&1 || { echo "error: docker not found" >&2; exit 2; }

DKMS_IMAGES=(dkms/api:dev dkms/s3dev:dev dkms/worker:dev dkms/embedder:dev)
for img in "${DKMS_IMAGES[@]}"; do
  if ! docker image inspect "$img" >/dev/null 2>&1; then
    echo "error: image $img is not built. Run 'make build' (api, s3dev) and 'make build-ml' (worker, embedder) first; this script does not build." >&2
    exit 2
  fi
done

# External images: read the pinned references from the Compose files, never a second copy.
ref_from_compose() {
  local file="$1" prefix="$2" refs count
  refs="$(grep -E "^[[:space:]]*image:[[:space:]]*${prefix}" "$file" \
    | sed -E 's/^[[:space:]]*image:[[:space:]]*//' | sort -u || true)"
  count="$(printf '%s\n' "$refs" | grep -c . || true)"
  if [[ "$count" != "1" ]]; then
    echo "error: expected exactly one ${prefix} image reference in ${file}, found ${count}" >&2
    exit 1
  fi
  if [[ "$refs" != *@sha256:* ]]; then
    echo "error: ${refs} in ${file} is not pinned by digest" >&2
    exit 1
  fi
  printf '%s\n' "$refs"
}
NGINX_REF="$(ref_from_compose compose.test.yaml nginxinc/nginx-unprivileged:)"
PG_REF="$(ref_from_compose compose.yaml pgvector/pgvector:)"

# name|reference. Names are used for file names in the committed and raw outputs.
TARGETS=(
  "dkms-api|dkms/api:dev"
  "dkms-s3dev|dkms/s3dev:dev"
  "dkms-worker|dkms/worker:dev"
  "dkms-embedder|dkms/embedder:dev"
  "nginx-gateway|${NGINX_REF}"
  "postgres-pgvector|${PG_REF}"
)

TS="$(date -u +%Y%m%dT%H%M%SZ)"
RAW="$REPO/.ci-logs/supply-chain-$TS"
mkdir -p "$RAW"/{images,sbom,grype,grype-db,tools,meta,work}
printf '%s\n' "${TARGETS[@]}" > "$RAW/targets.txt"
UIDGID="$(id -u):$(id -g)"

echo "supply-chain: raw outputs in $RAW"
echo "supply-chain: committed outputs in $OUT_DIR"

# Pull the tool images and the external images by digest (no-op when already present).
docker pull "$SYFT_IMAGE"
docker pull "$GRYPE_IMAGE"
for t in "${TARGETS[@]}"; do
  ref="${t#*|}"
  case "$ref" in
    *@sha256:*) docker pull "$ref" ;;
  esac
done

# Hardened run flags shared by the tool containers. The Docker socket is never mounted.
hardened=(
  --rm
  --cap-drop ALL
  --security-opt no-new-privileges:true
  --read-only
  --user "$UIDGID"
  -e HOME=/tmp
  -e GRYPE_CHECK_FOR_APP_UPDATE=false
)

docker run "${hardened[@]}" --network none "$SYFT_IMAGE" version -o json \
  > "$RAW/tools/syft-version.json"
docker run "${hardened[@]}" --network none "$GRYPE_IMAGE" version -o json \
  > "$RAW/tools/grype-version.json"

# Vulnerability DB: the only network step. Downloads into the raw cache directory.
docker run "${hardened[@]}" -v "$RAW/work:/tmp" \
  -e GRYPE_DB_CACHE_DIR=/db -v "$RAW/grype-db:/db" \
  "$GRYPE_IMAGE" db update
docker run "${hardened[@]}" --network none -v "$RAW/work:/tmp" \
  -e GRYPE_DB_AUTO_UPDATE=false -e GRYPE_DB_CACHE_DIR=/db -v "$RAW/grype-db:/db" \
  "$GRYPE_IMAGE" db status -o json > "$RAW/tools/grype-db-status.json"

for t in "${TARGETS[@]}"; do
  name="${t%%|*}"
  ref="${t#*|}"
  echo "supply-chain: [$name] $ref"

  docker image inspect "$ref" > "$RAW/meta/$name.inspect.json"
  docker save "$ref" -o "$RAW/images/$name.tar"

  mkdir -p "$RAW/work/syft-$name"
  docker run "${hardened[@]}" --network none \
    -e SYFT_CHECK_FOR_APP_UPDATE=false \
    -v "$RAW/work/syft-$name:/tmp" \
    -v "$RAW/images:/in:ro" \
    "$SYFT_IMAGE" "docker-archive:/in/$name.tar" -o cyclonedx-json \
    > "$RAW/sbom/$name.cdx.json"

  docker run "${hardened[@]}" --network none \
    -e GRYPE_DB_AUTO_UPDATE=false -e GRYPE_DB_CACHE_DIR=/db \
    -v "$RAW/work:/tmp" \
    -v "$RAW/grype-db:/db" \
    -v "$RAW/sbom:/in:ro" \
    "$GRYPE_IMAGE" "sbom:/in/$name.cdx.json" -o json \
    > "$RAW/grype/$name.json"

  # Heavy tarballs and their scratch space are not needed after scanning.
  rm -f "$RAW/images/$name.tar"
  rm -rf "$RAW/work/syft-$name"
done

# Commit the SBOMs: plain when at most 1.5 MB, otherwise gzip -n (deterministic, no name/time).
mkdir -p "$OUT_DIR/sbom"
SIZE_LIMIT=1572864
for t in "${TARGETS[@]}"; do
  name="${t%%|*}"
  rm -f "$OUT_DIR/sbom/$name.cdx.json" "$OUT_DIR/sbom/$name.cdx.json.gz"
  size="$(wc -c < "$RAW/sbom/$name.cdx.json")"
  if (( size > SIZE_LIMIT )); then
    gzip -9 -n -c "$RAW/sbom/$name.cdx.json" > "$OUT_DIR/sbom/$name.cdx.json.gz"
  else
    cp "$RAW/sbom/$name.cdx.json" "$OUT_DIR/sbom/$name.cdx.json"
  fi
done

GIT_COMMIT="$(git rev-parse HEAD)"
GIT_DIRTY="$(if [[ -n "$(git status --porcelain)" ]]; then echo true; else echo false; fi)"
python3 -I "$REPO/scripts/supply_chain_report.py" \
  --repo "$REPO" \
  --raw "$RAW" \
  --out "$OUT_DIR" \
  --targets "$RAW/targets.txt" \
  --generated-at "$TS" \
  --git-commit "$GIT_COMMIT" \
  --git-dirty "$GIT_DIRTY" \
  --syft-image "$SYFT_IMAGE" \
  --grype-image "$GRYPE_IMAGE"

echo "supply-chain: done. Raw outputs: $RAW"
echo "supply-chain: committed: $OUT_DIR"
