#!/bin/bash
set -euo pipefail
PROJECT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)"
docker build -f "$PROJECT_DIR/Dockerfile.agent" -t "${SMELT_AGENT_IMAGE:-smelt_agent}" "$PROJECT_DIR"
