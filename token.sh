#!/bin/bash
set -euo pipefail
PROJECT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"

bash "$PROJECT_DIR/logs.sh" --tail all "$@" | grep '^SMELT operator token: '
