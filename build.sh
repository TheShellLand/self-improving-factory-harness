#!/bin/bash
set -euo pipefail
PROJECT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
# Build the factory API image and the disposable worker image.
echo "Building the SMELT factory image..."
docker build -t "${SMELT_IMAGE:-smelt_factory}" "$PROJECT_DIR"
bash "$PROJECT_DIR/scripts/build_agent.sh"
