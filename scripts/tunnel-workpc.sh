#!/usr/bin/env bash
# Reverse SSH tunnel Work-PC -> VPS for OpenCode API.
# Runs on Work-PC; reads the current OpenCode port from
# service.json and reconnects when the port changes or ssh exits.
set -euo pipefail

VPS_HOST="${VPS_HOST:-}"
VPS_PORT="${VPS_PORT:-22}"
VPS_USER="${VPS_USER:-agent}"
REMOTE_BIND="${TUNNEL_REMOTE_BIND:-127.0.0.1:14937}"
KEY="${TUNNEL_KEY:-$HOME/.ssh/agent-console-tunnel}"
SERVICE_JSON="${OPENCODE_SERVICE_JSON:-$HOME/.local/state/opencode/service.json}"
POLL_SEC="${TUNNEL_POLL_SEC:-10}"
RECONNECT_SEC="${TUNNEL_RECONNECT_SEC:-5}"

log() {
  printf '%s %s\n' "$(date -Is)" "$*" >&2
}

read_opencode_port() {
  python3 - "$SERVICE_JSON" <<'PY'
import json
import sys
import urllib.parse

try:
    with open(sys.argv[1], encoding="utf-8") as fh:
        data = json.load(fh)
    url = data.get("url", "")
    port = urllib.parse.urlparse(url).port
    if port:
        print(port)
except Exception:
    pass
PY
}

child=""
current_port=""

cleanup() {
  if [[ -n "$child" ]] && kill -0 "$child" 2>/dev/null; then
    kill "$child" 2>/dev/null || true
    wait "$child" 2>/dev/null || true
  fi
}
trap cleanup EXIT INT TERM

if [[ -z "$VPS_HOST" ]]; then
  log "VPS_HOST is required (set it in environment or ~/.config/agent-console-tunnel.env)"
  exit 2
fi

while true; do
  port="$(read_opencode_port || true)"
  if [[ -z "$port" ]]; then
    log "no OpenCode port in $SERVICE_JSON; retry in ${RECONNECT_SEC}s"
    sleep "$RECONNECT_SEC"
    continue
  fi

  current_port="$port"
  log "starting tunnel ${REMOTE_BIND} -> 127.0.0.1:${port} via ${VPS_USER}@${VPS_HOST}"

  ssh -N -T \
    -o BatchMode=yes \
    -o IdentitiesOnly=yes \
    -o ExitOnForwardFailure=yes \
    -o ServerAliveInterval=30 \
    -o ServerAliveCountMax=3 \
    -o ConnectTimeout=10 \
    -i "$KEY" \
    -p "$VPS_PORT" \
    -R "${REMOTE_BIND}:127.0.0.1:${port}" \
    "${VPS_USER}@${VPS_HOST}" &
  child=$!

  while kill -0 "$child" 2>/dev/null; do
    sleep "$POLL_SEC"
    new_port="$(read_opencode_port || true)"
    if [[ -n "$new_port" && "$new_port" != "$current_port" ]]; then
      log "OpenCode port changed ${current_port} -> ${new_port}; reconnecting"
      kill "$child" 2>/dev/null || true
      wait "$child" 2>/dev/null || true
      child=""
      break
    fi
  done

  if [[ -n "$child" ]]; then
    wait "$child" 2>/dev/null || true
    child=""
  fi
  log "ssh exited; reconnect in ${RECONNECT_SEC}s"
  sleep "$RECONNECT_SEC"
done
