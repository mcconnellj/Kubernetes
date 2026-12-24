#!/bin/bash
# Control script for the Mac 1 OpenCode voice agent LaunchAgent and microphone mute.
set -u

LABEL="com.global-cloudwork.voice-agent"
UID_NUM="$(id -u)"
TARGET="gui/${UID_NUM}/${LABEL}"
PLIST="${HOME}/Library/LaunchAgents/${LABEL}.plist"
VOICE_DIR="${HOME}/.local/share/global-cloudwork-voice"
STATE_DIR="${VOICE_DIR}/state"
MUTE_MARK="${STATE_DIR}/mic-muted"
VOLUME_FILE="${STATE_DIR}/mic-volume"

mkdir -p "${STATE_DIR}"

is_loaded() { launchctl print "${TARGET}" >/dev/null 2>&1; }

get_pid() {
  launchctl print "${TARGET}" 2>/dev/null | awk '/^[[:space:]]*pid = / {print $3; exit}'
}

process_state() {
  local pid="$1"
  [ -n "${pid}" ] || return 1
  ps -o state= -p "${pid}" 2>/dev/null | tr -d '[:space:]'
}

start_agent() {
  launchctl enable "${TARGET}" >/dev/null 2>&1 || true
  if ! is_loaded; then
    launchctl bootstrap "gui/${UID_NUM}" "${PLIST}" >/dev/null 2>&1 || true
    sleep 0.5
  fi
  local pid
  pid="$(get_pid)"
  if [ -n "${pid}" ]; then
    kill -CONT "${pid}" >/dev/null 2>&1 || true
  else
    launchctl kickstart "${TARGET}" >/dev/null 2>&1 || true
  fi
}

play_agent() {
  if ! is_loaded; then
    start_agent
    return
  fi
  local pid state
  pid="$(get_pid)"
  state="$(process_state "${pid}")"
  if [ -z "${pid}" ]; then
    launchctl kickstart "${TARGET}" >/dev/null 2>&1 || true
  elif [ "${state#T}" != "${state}" ]; then
    kill -CONT "${pid}" >/dev/null 2>&1 || true
  else
    launchctl kickstart -k "${TARGET}" >/dev/null 2>&1 || true
  fi
}

pause_agent() {
  if ! is_loaded; then return; fi
  local pid state
  pid="$(get_pid)"
  [ -n "${pid}" ] || return
  state="$(process_state "${pid}")"
  case "${state}" in
    T*) ;;
    *) kill -STOP "${pid}" >/dev/null 2>&1 || true ;;
  esac
}

stop_agent() {
  local pid
  pid="$(get_pid)"
  if [ -n "${pid}" ]; then
    kill -CONT "${pid}" >/dev/null 2>&1 || true
  fi
  launchctl bootout "${TARGET}" >/dev/null 2>&1 || true
  launchctl disable "${TARGET}" >/dev/null 2>&1 || true
  sleep 0.2
  pid="$(get_pid)"
  if [ -n "${pid}" ]; then
    kill -TERM "${pid}" >/dev/null 2>&1 || true
  fi
}

refresh_agent() {
  if ! is_loaded; then
    start_agent
    return
  fi
  local pid
  pid="$(get_pid)"
  if [ -n "${pid}" ]; then
    kill -CONT "${pid}" >/dev/null 2>&1 || true
  fi
  launchctl kickstart -k "${TARGET}" >/dev/null 2>&1 || true
}

get_input_volume() {
  osascript -e 'input volume of (get volume settings)' 2>/dev/null | tr -d '[:space:]'
}

set_input_volume() {
  osascript -e "set volume input volume $1" >/dev/null 2>&1 || true
}

toggle_mute() {
  if [ -f "${MUTE_MARK}" ]; then
    local target
    target="$(cat "${VOLUME_FILE}" 2>/dev/null || echo 75)"
    case "${target}" in ''|*[!0-9]*) target=75 ;; esac
    [ "${target}" -gt 0 ] 2>/dev/null || target=75
    set_input_volume "${target}"
    rm -f "${MUTE_MARK}"
  else
    local cur
    cur="$(get_input_volume)"
    case "${cur}" in ''|*[!0-9]*) cur=75 ;; esac
    [ "${cur}" -gt 0 ] 2>/dev/null || cur=75
    printf '%s\n' "${cur}" > "${VOLUME_FILE}"
    set_input_volume 0
    touch "${MUTE_MARK}"
  fi
}

case "${1:-status}" in
  play) play_agent ;;
  pause) pause_agent ;;
  stop) stop_agent ;;
  refresh) refresh_agent ;;
  mute-toggle) toggle_mute ;;
  status)
    if is_loaded; then
      pid="$(get_pid)"
      printf 'loaded pid=%s state=%s muted=%s\n' "${pid:-none}" "$(process_state "${pid}")" "$([ -f "${MUTE_MARK}" ] && echo yes || echo no)"
    else
      printf 'stopped muted=%s\n' "$([ -f "${MUTE_MARK}" ] && echo yes || echo no)"
    fi
    ;;
  *) printf 'usage: %s {play|pause|stop|refresh|mute-toggle|status}\n' "$0" >&2; exit 2 ;;
esac
