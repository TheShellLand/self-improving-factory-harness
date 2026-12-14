#!/bin/bash
set -euo pipefail
PROJECT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
# Build the SMELT subagent runtime image
echo "Building SMELT subagent image..."
docker build -t "${SMELT_IMAGE:-smelt_factory}" "$PROJECT_DIR"
if [ $? -eq 0 ]; then
    echo "Build Successful."
else
    echo "Build Failed."
    exit 1
fi
