#!/usr/bin/env bash
set -euo pipefail
root="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd -P)"
cd "$root"
export STRATEGY_BROKER_DIR="$HOME/.local/run/zergs-strategy"
service="zergs-strategy-broker.service"
systemctl --user start "$service"
for ((i=0;i<60;i++)); do
  if systemctl --user is-active --quiet "$service" && [[ -S "$STRATEGY_BROKER_DIR/runner.sock" ]] &&
     "$root/backend/.venv/bin/python" - "$STRATEGY_BROKER_DIR/runner.sock" <<'PY_READY'
import socket, sys
with socket.socket(socket.AF_UNIX) as s:
    s.settimeout(.3)
    try:
        s.connect(sys.argv[1])
    except OSError:
        sys.exit(1)
PY_READY
  then
    exec docker compose -f compose.yaml -f compose.python.yaml up -d "$@"
  fi
  sleep 1
done
echo "Broker socket unavailable. Check: journalctl --user -u $service -n 50" >&2
exit 1
