#!/bin/bash
set -euo pipefail
PROJECT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
# Opens an interactive bash shell in the smelt_factory container
IMAGE="${SMELT_IMAGE:-smelt_factory}"

echo "Entering test shell... Type 'exit' to leave."
docker run -it --rm --label smelt.role=test \
    --network host \
    -e SMELT_VIEWPORT="1920x1080" \
    -v "$PROJECT_DIR:/app" \
    -w /app \
    "$IMAGE" /bin/bash
