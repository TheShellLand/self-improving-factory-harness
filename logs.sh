#!/bin/bash
set -euo pipefail

exec docker logs --tail 100 "$@" smelt-api
