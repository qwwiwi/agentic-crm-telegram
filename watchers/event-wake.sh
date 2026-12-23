#!/usr/bin/env bash
# event-wake.sh -- wake a live agent session ONLY when a cheap gate finds work.
#
# Usage: event-wake.sh <name> <check-script> <prompt-file>
#
# launchd or systemd runs this on a short interval. The check script does the cheap
# pre-check without a model. Only when it prints a line starting with "WAKE:" is
# "<prompt text> + Gate report" pasted into the agent's tmux session. Otherwise
# nothing touches the session and no tokens are spent.
#
# Check-script contract:
#   - prints a report; a line starting with "WAKE:" means "inject";
#   - "<check-script> --commit" is called ONLY after a real injection, so the gate
#     advances its "seen" state then (a skipped wake is retried on the next run).
#
# Safety: skip when the session is missing, when the pane is a shell or a remote client, when a
# dialog or permission prompt is open; strip control characters from the report;
# bracketed paste, then Enter. The report is only ever handled as text.
#
# DRY_RUN=1  run the check, print what WOULD be injected; no tmux, no state changes.
# Pause:     create the file <state dir>/PAUSE to stop all wakes.
# Log:       <state dir>/event-wake.log, one line per run.
set -euo pipefail
umask 077

NAME="${1:?usage: event-wake.sh <name> <check-script> <prompt-file>}"
CHECK="${2:?missing check-script}"
PROMPT_FILE="${3:?missing prompt-file}"
if ! [[ "$NAME" =~ ^[A-Za-z0-9_-]+$ ]]; then
  echo "name may contain only letters, digits, '_' and '-'" >&2
  exit 2
fi
case "$CHECK" in */*) ;; *) CHECK="./$CHECK" ;; esac

DIR="$(cd "$(dirname "$0")" && pwd)"
# shellcheck source=lib.sh
. "$DIR/lib.sh"
load_config "$DIR"

TMUX_BIN="${TMUX_BIN:-$(command -v tmux || true)}"
SESSION="${TMUX_SESSION:-}"
STATE_DIR="$WATCHERS_STATE_DIR"
PAUSE_FILE="$STATE_DIR/PAUSE"
LOG="$STATE_DIR/event-wake.log"
LAST_WAKE="$STATE_DIR/event-wake-$NAME.lastwake"   # "<epoch> <signature>"
CHECK_TIMEOUT_S="${CHECK_TIMEOUT_S:-300}"
REPEAT_MIN="${WAKE_REPEAT_MIN:-60}"                # an identical report is re-injected at most this often
REPORT_MAX="${REPORT_MAX:-6000}"                   # gate output pasted into the session, whole lines only
DRY="${DRY_RUN:-0}"

mkdir -p "$STATE_DIR"

ts() { date -u +%FT%TZ; }
# log <verdict> [detail] -- detail is flattened to one short line
log() {
  local verdict="$1" detail="${2:-}"
  [ "$DRY" = "1" ] && verdict="dry-run:$verdict"
  detail="$(printf '%s' "$detail" | tr '\n\t' '  ')"
  echo "$(ts) $NAME $verdict${detail:+ | ${detail:0:220}}" >> "$LOG"
}

# --- 0. Kill switch ------------------------------------------------------------
if [ -f "$PAUSE_FILE" ]; then
  log "skip-pause"; exit 0
fi
if [ ! -x "$CHECK" ]; then
  log "skip-check-missing" "$CHECK"; exit 0
fi
if [ ! -f "$PROMPT_FILE" ]; then
  log "skip-prompt-missing" "$PROMPT_FILE"; exit 0
fi

# --- 1. Run the cheap gate -----------------------------------------------------
TIMEOUT_BIN="$(command -v gtimeout || command -v timeout || true)"
RC=0
if [ -n "$TIMEOUT_BIN" ]; then
  OUT="$("$TIMEOUT_BIN" "$CHECK_TIMEOUT_S" "$CHECK" 2>&1)" || RC=$?
else
  OUT="$("$CHECK" 2>&1)" || RC=$?
fi
# Control characters (ESC above all) could end the bracketed paste and type into the terminal.
OUT="$(printf '%s' "$OUT" | LC_ALL=C tr -d '\000-\010\013-\037\177')"
WAKE_LINE="$(printf '%s\n' "$OUT" | grep -m1 '^WAKE:' || true)"

if [ -z "$WAKE_LINE" ]; then
  if [ "$RC" -ne 0 ]; then
    log "skip-check-error" "rc=$RC $(printf '%s' "$OUT" | tail -1)"
  else
    log "quiet" "$(printf '%s' "$OUT" | tail -1)"
  fi
  [ "$DRY" = "1" ] && printf '=== DRY_RUN %s: quiet (rc=%s) ===\n%s\n' "$NAME" "$RC" "$OUT"
  exit 0
fi

# Repeat signature: the WAKE line plus a checksum of the item lines ("- ..."),
# so a changed item list is never muted as a repeat.
ITEMS_SIG="$( { printf '%s\n' "$OUT" | grep '^- ' || true; } | cksum | tr ' ' '-')"
REPEAT_SIG="$WAKE_LINE #$ITEMS_SIG"

# --- 2. Build the prompt -------------------------------------------------------
REPORT=""
while IFS= read -r line; do
  [ $((${#REPORT} + ${#line})) -gt "$REPORT_MAX" ] && break
  REPORT="$REPORT$line"$'\n'
done <<<"$OUT"
PROMPT="$(cat "$PROMPT_FILE")

Gate report:
$REPORT"

if [ "$DRY" = "1" ]; then
  printf '=== DRY_RUN %s: WOULD INJECT into %s ===\n%s\n=== end ===\n' "$NAME" "${SESSION:-<TMUX_SESSION not set>}" "$PROMPT"
  log "wake" "$WAKE_LINE"
  exit 0
fi

# --- 3. Repeat suppression -----------------------------------------------------
NOW="$(date +%s)"
if [ -f "$LAST_WAKE" ]; then
  LAST_TS="$(cut -d' ' -f1 "$LAST_WAKE" 2>/dev/null || echo 0)"
  LAST_LINE="$(cut -d' ' -f2- "$LAST_WAKE" 2>/dev/null || true)"
  if [ "$LAST_LINE" = "$REPEAT_SIG" ] && [ $((NOW - ${LAST_TS:-0})) -lt $((REPEAT_MIN * 60)) ]; then
    log "skip-repeat" "$WAKE_LINE"; exit 0
  fi
fi

# --- 4. Session guards ---------------------------------------------------------
if [ -z "$SESSION" ] || [ -z "$TMUX_BIN" ]; then
  log "skip-config" "set TMUX_SESSION and install tmux"; exit 0
fi
TMUX_CMD=("$TMUX_BIN" -u)
if [ -n "${TMUX_SOCKET:-}" ]; then
  TMUX_CMD+=(-L "$TMUX_SOCKET")
fi

if ! "${TMUX_CMD[@]}" has-session -t "$SESSION" 2>/dev/null; then
  log "skip-no-session" "$WAKE_LINE"; exit 0
fi
PANE_CMD="$("${TMUX_CMD[@]}" display-message -p -t "$SESSION" '#{pane_current_command}' 2>/dev/null || true)"
case "$PANE_CMD" in
  ''|zsh|-zsh|bash|-bash|sh|-sh|dash|-dash|ksh|-ksh|csh|-csh|tcsh|-tcsh|fish|-fish|login|nu|pwsh|ssh|mosh-client|sudo|su|docker|podman|kubectl)
    log "skip-shell" "pane shows '$PANE_CMD', the agent is not in the foreground"; exit 0 ;;
esac
# Optional allow list: stricter than the shell list above (covers ssh, editors, REPLs).
if [ -n "${AGENT_PANE_COMMANDS:-}" ]; then
  case " $AGENT_PANE_COMMANDS " in
    *" $PANE_CMD "*) ;;
    *) log "skip-pane-not-allowed" "pane shows '$PANE_CMD'"; exit 0 ;;
  esac
fi
if ! PANE_FULL="$("${TMUX_CMD[@]}" capture-pane -p -t "$SESSION" 2>/dev/null)"; then
  log "skip-no-capture" "$WAKE_LINE"; exit 0
fi
PANE_TXT="$(printf '%s\n' "$PANE_FULL" | tail -30)"
DIALOG_RE='Do you want|Would you like|Yes, and|No, and tell|❯ 1\.|❯ 2\.|1\. Yes|Approve this|permission to|Select an option'
if grep -qiE "$DIALOG_RE" <<<"$PANE_TXT"; then
  log "skip-dialog" "a dialog or permission prompt is open, not confirming it for the owner"; exit 0
fi

# --- 5. Inject via bracketed paste, then Enter ---------------------------------
# A named buffer: two watchers running at once must not paste each other's text.
printf '%s' "$PROMPT" | "${TMUX_CMD[@]}" load-buffer -b "watch-$NAME" -
"${TMUX_CMD[@]}" paste-buffer -p -d -b "watch-$NAME" -t "$SESSION"
sleep 1
"${TMUX_CMD[@]}" send-keys -t "$SESSION" Enter
printf '%s %s\n' "$NOW" "$REPEAT_SIG" > "$LAST_WAKE"
log "wake" "$WAKE_LINE"

# --- 6. The session got the work: let the gate advance its state ---------------
if ! "$CHECK" --commit >/dev/null 2>&1; then
  log "commit-failed" "$CHECK --commit"
fi
