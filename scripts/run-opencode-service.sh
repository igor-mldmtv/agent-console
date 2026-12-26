#!/usr/bin/env bash
# Run the bundled OpenCode CLI as headless shared service (no GUI/keyring).
# Used by systemd user unit opencode-serve.service.
set -euo pipefail

CLI="$(find "$HOME/.config/ai.opencode.desktop/cli" -maxdepth 2 -type f -name opencode-cli -executable 2>/dev/null | sort -V | tail -n 1 || true)"
if [ -z "$CLI" ] || [ ! -x "$CLI" ]; then
    echo "run-opencode-service: opencode-cli not found under ~/.config/ai.opencode.desktop/cli" >&2
    exit 1
fi

# On reboot an old service.json may point to a dead pid/port. Remove it,
# otherwise --service may try to attach to the stale registration.
SERVICE_JSON="${XDG_STATE_HOME:-$HOME/.local/state}/opencode/service.json"
if [ -f "$SERVICE_JSON" ]; then
    alive="$(python3 - "$SERVICE_JSON" <<'PY'
import json, os, sys
try:
    pid = int(json.load(open(sys.argv[1], encoding="utf-8")).get("pid") or 0)
    os.kill(pid, 0)
    print("yes")
except Exception:
    print("no")
PY
)"
    if [ "$alive" != "yes" ]; then
        echo "run-opencode-service: removing stale $SERVICE_JSON"
        rm -f "$SERVICE_JSON"
    fi
fi

exec "$CLI" serve --service
