#!/bin/bash
set -euo pipefail
PROJECT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)"
IMAGE="${SMELT_AGENT_IMAGE:-smelt_agent}"
BUILD_DIR="$(mktemp -d)"
trap 'rm -f "$BUILD_DIR/image-id" && rmdir "$BUILD_DIR"' EXIT
docker build --no-cache -f "$PROJECT_DIR/Dockerfile.agent" \
    --iidfile "$BUILD_DIR/image-id" "$PROJECT_DIR"
CANDIDATE="$(cat "$BUILD_DIR/image-id")"
SMELT_AGENT_IMAGE="$CANDIDATE" bash "$PROJECT_DIR/scripts/check_agent_rpc.sh"
docker image tag "$CANDIDATE" "$IMAGE"
