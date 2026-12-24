#!/usr/bin/env bash
set -euo pipefail

VOICE_DIR="${VOICE_DIR:-${HOME}/.local/share/global-cloudwork-voice}"
if [[ -f "${VOICE_DIR}/voice.env" ]]; then
  set -a
  # shellcheck disable=SC1091
  . "${VOICE_DIR}/voice.env"
  set +a
fi
export PATH="${HOME}/.opencode/bin:/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin:${PATH:-}"
export OPENCODE_BIN="${OPENCODE_BIN:-${HOME}/.opencode/bin/opencode}"
exec "${VOICE_DIR}/venv/bin/python" "${VOICE_DIR}/voice_agent.py" "$@"
