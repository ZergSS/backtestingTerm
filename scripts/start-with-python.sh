#!/usr/bin/env bash
# Compatibility convenience command; Docker Compose is now the only runtime.
set -euo pipefail
root="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd -P)"
cd "$root"
exec docker compose up -d "$@"
