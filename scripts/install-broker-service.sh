#!/usr/bin/env bash
# Install as current Linux user. No sudo or changes to Docker privileges.
set -euo pipefail
root="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd -P)"
python="$root/backend/.venv/bin/python"
service="zergs-strategy-broker.service"
run_dir="$HOME/.local/run/zergs-strategy"
unit_dir="${XDG_CONFIG_HOME:-$HOME/.config}/systemd/user"

if [[ ! -x "$python" ]]; then
  echo "Missing backend virtualenv. Run (cd backend && uv sync) first." >&2; exit 1
fi
command -v docker >/dev/null || { echo "Docker CLI not found" >&2; exit 1; }
systemctl --user show-environment >/dev/null || { echo "User systemd session unavailable" >&2; exit 1; }
# Refuse to compete with a manually started broker. Never kill its process.
if ! systemctl --user is-active --quiet "$service" && [[ -S "$run_dir/runner.sock" ]]; then
  if "$python" - "$run_dir/runner.sock" <<'PY'
import socket, sys
with socket.socket(socket.AF_UNIX) as s:
    s.settimeout(.5)
    try:
        s.connect(sys.argv[1])
    except ConnectionRefusedError:
        sys.exit(1)  # safe stale socket handled by the broker lock
    except OSError:
        sys.exit(0)  # uncertain: fail closed
PY
  then
    echo "A broker may already be running. Stop the manual broker (Ctrl+C), then retry." >&2; exit 1
  fi
fi
install -d -m 700 "$run_dir"
mkdir -p "$unit_dir"
# Encode operator-controlled absolute paths for systemd, including spaces.
quote() {
  local value="$1"
  [[ "$value" != *$'\n'* && "$value" != *$'\r'* ]] || return 1
  value="${value//\\/\\\\}"; value="${value//\"/\\\"}"; value="${value//%/%%}"; value="${value//\$/\$\$}"
  printf '"%s"' "$value"
}
workdir="${root//%/%%}/backend"
exe=$(quote "$python")
sock=$(quote "$run_dir/runner.sock")
search_path=$(quote "PATH=$PATH")
unit="$unit_dir/$service"
tmp=$(mktemp "$unit_dir/.zergs-broker.XXXXXX")
trap 'rm -f -- "$tmp"' EXIT
cat > "$tmp" <<UNIT
[Unit]
Description=ZergsTraidingView local isolated strategy broker
StartLimitIntervalSec=0

[Service]
Type=simple
WorkingDirectory=$workdir
ExecStart=$exe -m app.strategies.isolated.broker --socket $sock
Environment=$search_path
UMask=0077
Restart=on-failure
RestartSec=10
TimeoutStopSec=45
KillMode=mixed

[Install]
WantedBy=default.target
UNIT
chmod 600 "$tmp"
mv -f -- "$tmp" "$unit"
systemctl --user daemon-reload
systemctl --user enable --now "$service"
echo "Broker enabled for user login. Status: systemctl --user status $service"
