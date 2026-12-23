#!/usr/bin/env bash
# lib.sh -- config loading shared by event-wake.sh and the gates. Source it, do not run it.

# load_config <watchers-dir>
# Reads $WATCHERS_CONFIG (default: <watchers-dir>/config.env) and exports every variable.
# The config file is shell code written by you: keep it private and never put chat data into it.
load_config() {
  local dir="$1"
  local config="${WATCHERS_CONFIG:-$dir/config.env}"
  if [ -f "$config" ]; then
    set -a
    # shellcheck disable=SC1090
    . "$config"
    set +a
  elif [ -n "${WATCHERS_CONFIG:-}" ]; then
    echo "config not found: $config" >&2
    return 2
  fi
  export WATCHERS_STATE_DIR="${WATCHERS_STATE_DIR:-${XDG_STATE_HOME:-$HOME/.local/state}/chat-watchers}"
}
