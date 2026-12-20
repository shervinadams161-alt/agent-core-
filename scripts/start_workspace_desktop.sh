#!/usr/bin/env bash
set -euo pipefail

DISPLAY_NUM="${DISPLAY:-:99}"
SCREEN_GEOM="${WORKSPACE_SCREEN:-1280x800x24}"
VNC_PORT="${VNC_PORT:-5900}"
NOVNC_PORT="${NOVNC_PORT:-6080}"
NOVNC_WEB_ROOT="/usr/share/novnc"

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

echo "Workspace desktop ready on DISPLAY=${DISPLAY_NUM} (noVNC port ${NOVNC_PORT})."
wait -n "${PIDS[@]}"
