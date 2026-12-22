#!/usr/bin/env bash
set -euo pipefail

DISPLAY_NUM="${DISPLAY:-:99}"
SCREEN_GEOM="${WORKSPACE_SCREEN:-1280x800x24}"
VNC_PORT="${VNC_PORT:-5900}"
NOVNC_PORT="${NOVNC_PORT:-6080}"
NOVNC_WEB_ROOT="/usr/share/novnc"

# START_API=false runs the desktop only, without the agent_core HTTP API.
START_API="${START_API:-true}"
export AGENT_CORE_API_HOST="${AGENT_CORE_API_HOST:-0.0.0.0}"
export AGENT_CORE_API_PORT="${AGENT_CORE_API_PORT:-8430}"

mkdir -p \
  "${AGENT_CORE_WORKSPACE_DIR:-/data/workspace_data}/browser_profile" \
  "${AGENT_CORE_WORKSPACE_DIR:-/data/workspace_data}/projects" \
  "${AGENT_CORE_WORKSPACE_DIR:-/data/workspace_data}/artifacts"

PIDS=()

cleanup() {
  local exit_code=$?
  for pid in "${PIDS[@]:-}"; do
    if kill -0 "$pid" 2>/dev/null; then
      kill -TERM "$pid" 2>/dev/null || true
    fi
  done
  wait 2>/dev/null || true
  exit "$exit_code"
}

trap cleanup SIGTERM SIGINT EXIT

Xvfb "$DISPLAY_NUM" -screen 0 "$SCREEN_GEOM" -nolisten tcp &
PIDS+=($!)

# Wait briefly for X display socket before starting window manager
sleep 1

DISPLAY="$DISPLAY_NUM" fluxbox >/tmp/fluxbox.log 2>&1 &
PIDS+=($!)

X11VNC_ARGS=(
  -display "$DISPLAY_NUM"
  -rfbport "$VNC_PORT"
  -forever
  -shared
  -localhost
)

if [[ -n "${VNC_PASSWORD:-}" ]]; then
  PASSFILE="$(mktemp /tmp/.x11vnc_pass.XXXXXX)"
  chmod 600 "$PASSFILE"
  x11vnc -storepasswd "$VNC_PASSWORD" "$PASSFILE" >/dev/null 2>&1
  X11VNC_ARGS+=(-rfbauth "$PASSFILE")
else
  X11VNC_ARGS+=(-nopw)
fi

x11vnc "${X11VNC_ARGS[@]}" >/tmp/x11vnc.log 2>&1 &
PIDS+=($!)

if [[ -n "${PASSFILE:-}" && -f "${PASSFILE:-}" ]]; then
  sleep 0.5
  rm -f "$PASSFILE"
fi

websockify --web="$NOVNC_WEB_ROOT" "0.0.0.0:${NOVNC_PORT}" "127.0.0.1:${VNC_PORT}" &
PIDS+=($!)

# The API refuses a non-loopback bind without a token. Any process that exits stops the
# container (see `wait -n` below), so check first and keep the desktop usable without it.
api_can_bind() {
  case "$AGENT_CORE_API_HOST" in
    127.* | ::1 | localhost) return 0 ;;
  esac
  [[ -n "${AGENT_CORE_API_TOKEN:-}" ]]
}

case "${START_API,,}" in
  false | 0 | no | off)
    echo "agent_core API disabled (START_API=${START_API}); running desktop only."
    ;;
  *)
    if api_can_bind; then
      python3 -m agent_core serve &
      PIDS+=($!)
      echo "agent_core API starting on ${AGENT_CORE_API_HOST}:${AGENT_CORE_API_PORT}."
    else
      echo "WARNING: agent_core API not started: set AGENT_CORE_API_TOKEN (e.g. in .env) to" \
        "serve on ${AGENT_CORE_API_HOST}, or START_API=false to silence this." >&2
    fi
    ;;
esac

echo "Workspace desktop ready on DISPLAY=${DISPLAY_NUM} (noVNC port ${NOVNC_PORT})."
wait -n "${PIDS[@]}"
