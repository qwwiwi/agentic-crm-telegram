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
#   - a line "REPORT-ID: <8-64 hex digits>" names the report by its items: the same items that were not
#     committed give the same id. Without it the id is a checksum of the WAKE line and the "- " lines;
#   - the report is never cut here: the check itself keeps it within REPORT_MAX and leaves the rest for
#     the next run. A longer one is a failure of the check;
#   - "<check-script> --commit <id>" is called ONLY after that report was sent, so the gate
#     advances its "seen" state then (a skipped wake is retried on the next run);
#   - a non-zero exit without "WAKE:" is a failure. Two failures in a row wake the agent
#     with an ALERT, at most once a day; one success resets the count.
#
# Delivery is at least once: a terminal does not confirm anything. The last line of the text is the id of
# the report, it is saved right after Enter and not sent again for WAKE_REPEAT_MIN minutes; the agent
# ignores an id it has already worked on.
#
# Safety: skip when the session is missing, when the pane is a shell or a remote client, when a
# dialog or permission prompt is open, and look at the pane again before Enter; a text left without
# Enter is sent and committed before the check runs again; strip control characters from the report;
# bracketed paste, then Enter. The report is only ever handled as text.
# One run per name at a time, one paste into the session at a time; a hung check is killed.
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
case "$CHECK" in /*) ;; *) CHECK="$PWD/$CHECK" ;; esac   # another watcher may have to commit it

DIR="$(cd "$(dirname "$0")" && pwd)"
# shellcheck source=lib.sh
. "$DIR/lib.sh"
load_config "$DIR"

TMUX_BIN="${TMUX_BIN:-$(command -v tmux || true)}"
SESSION="${TMUX_SESSION:-}"
STATE_DIR="$WATCHERS_STATE_DIR"
PAUSE_FILE="$STATE_DIR/PAUSE"
LOG="$STATE_DIR/event-wake.log"
LAST_WAKE="$STATE_DIR/event-wake-$NAME.lastwake"   # "<epoch> <report id> sent|done", done = committed
FAILS="$STATE_DIR/event-wake-$NAME.fails"          # failures in a row
ALERTED="$STATE_DIR/event-wake-$NAME.alerted"      # epoch of the last ALERT about a broken check
# and unsent-<pane>: a text pasted there and not sent yet, see finish_unsent
CHECK_TIMEOUT_S="${CHECK_TIMEOUT_S:-300}"
REPEAT_MIN="${WAKE_REPEAT_MIN:-60}"                # the same report id is sent at most this often
REPORT_MAX="${REPORT_MAX:-6000}"                   # the longest report, the checks keep to it
DRY="${DRY_RUN:-0}"
ALERT_AFTER=2                                      # failures in a row before the ALERT
ALERT_EVERY_S=86400                                # and not more often than this

for value in "$CHECK_TIMEOUT_S" "$REPEAT_MIN" "$REPORT_MAX"; do
  if ! [[ "$value" =~ ^[0-9]{1,9}$ ]]; then
    echo "CHECK_TIMEOUT_S, WAKE_REPEAT_MIN and REPORT_MAX must be whole numbers" >&2
    exit 2
  fi
done
# Bash reads "08" as a broken octal number.
CHECK_TIMEOUT_S=$((10#$CHECK_TIMEOUT_S))
REPEAT_MIN=$((10#$REPEAT_MIN))
REPORT_MAX=$((10#$REPORT_MAX))

mkdir -p "$STATE_DIR"

ts() { date -u +%FT%TZ; }
# log <verdict> [detail] -- detail is flattened to one short line
log() {
  local verdict="$1" detail="${2:-}"
  [ "$DRY" = "1" ] && verdict="dry-run:$verdict"
  detail="$(printf '%s' "$detail" | tr '\n\t' '  ')"
  echo "$(ts) $NAME $verdict${detail:+ | ${detail:0:220}}" >> "$LOG"
}

# read_number <file> -- the number stored there, 0 when the file is missing or damaged
read_number() {
  local value=""
  [ -f "$1" ] && value="$(head -n 1 "$1" 2>/dev/null || true)"
  if [[ "$value" =~ ^[0-9]{1,12}$ ]]; then echo "$((10#$value))"; else echo 0; fi
}

OUT_FILE=""   # output of the running check
CHILD=""      # process group of the running check
cleanup() {
  [ -n "$CHILD" ] && kill -KILL -- "-$CHILD" 2>/dev/null
  [ -n "$OUT_FILE" ] && rm -f "$OUT_FILE"
  return 0
}
trap cleanup EXIT
trap 'exit 143' HUP INT TERM

# take_lock <file descriptor> <seconds to wait> <verdict> <detail> -- go on alone, or log and exit.
# The kernel holds the lock on the open file and drops it when this process ends, whatever ended it:
# there is no stale lock to take over. Python, because macOS has no flock command; the gates need it anyway.
take_lock() {
  local rc=0
  "${PYTHON_BIN:-python3}" -I -c '
import fcntl, sys, time
deadline = time.monotonic() + int(sys.argv[2])
while True:
    try:
        fcntl.flock(int(sys.argv[1]), fcntl.LOCK_EX | fcntl.LOCK_NB)
        sys.exit(0)
    except BlockingIOError:
        if time.monotonic() >= deadline:
            sys.exit(75)
        time.sleep(0.2)
' "$1" "$2" || rc=$?
  case "$rc" in
    0) return 0 ;;
    75) log "$3" "$4"; exit 0 ;;
  esac
  log "lock-error" "${PYTHON_BIN:-python3} failed (rc=$rc), nothing is being watched"
  echo "event-wake: cannot take a lock, check PYTHON_BIN" >&2
  exit 1
}

# run_limited <output file> <command...> -- stop the command and its children after
# CHECK_TIMEOUT_S seconds, return 124 then. Plain bash: macOS has no "timeout".
run_limited() {
  # SECONDS counts whole seconds: +1, so that the command never gets less than its time.
  local out="$1" rc=0 deadline=$((SECONDS + CHECK_TIMEOUT_S + 1))
  shift
  set -m   # job control gives the command its own process group
  # 8 and 9 are the locks: a process the command leaves behind must not keep them.
  "$@" >"$out" 2>&1 </dev/null 8>&- 9>&- &
  CHILD=$!
  set +m
  while kill -0 "$CHILD" 2>/dev/null; do
    if [ "$SECONDS" -ge "$deadline" ]; then
      kill -TERM -- "-$CHILD" 2>/dev/null || true
      sleep 2
      kill -KILL -- "-$CHILD" 2>/dev/null || true
      wait "$CHILD" 2>/dev/null || true
      CHILD=""
      return 124
    fi
    sleep 0.2
  done
  wait "$CHILD" 2>/dev/null || rc=$?
  CHILD=""
  return "$rc"
}

# --- 0. Kill switch and lock ---------------------------------------------------
if [ -f "$PAUSE_FILE" ]; then
  log "skip-pause"; exit 0
fi
if [ "$DRY" != "1" ]; then
  exec 8>>"$STATE_DIR/event-wake-$NAME.flock"
  take_lock 8 0 "skip-locked" "another run of '$NAME' is still working"
fi
if [ ! -f "$PROMPT_FILE" ]; then
  log "skip-prompt-missing" "$PROMPT_FILE"; exit 0
fi

# --- 1. The session ------------------------------------------------------------
TMUX_CMD=("$TMUX_BIN" -u)
if [ -n "${TMUX_SOCKET:-}" ]; then
  TMUX_CMD+=(-L "$TMUX_SOCKET")
fi
# A tmux client that hangs must not keep the locks 8 and 9 after this run was killed: neither the client
# nor the subshell that waits for its answer gets them.
tmux_do() { "${TMUX_CMD[@]}" "$@" 8>&- 9>&-; }
# tmux_ask <command...> -- the answer goes to REPLY
tmux_ask() { REPLY="$(exec 8>&- 9>&-; "${TMUX_CMD[@]}" "$@" 2>/dev/null)"; }

DIALOG_RE='Do you want|Would you like|Yes, and|No, and tell|❯ 1\.|❯ 2\.|1\. Yes|Approve this|permission to|Select an option'

# pane_ready <verdict suffix> -- 0 when text may be typed into the pane, else log why not.
# Leaves what the pane shows in PANE_TEXT.
PANE_TEXT=""
pane_ready() {
  local suffix="$1" pane_cmd
  tmux_ask display-message -p -t "$PANE" '#{pane_current_command}' || true
  pane_cmd="$REPLY"
  case "$pane_cmd" in
    ''|zsh|-zsh|bash|-bash|sh|-sh|dash|-dash|ksh|-ksh|csh|-csh|tcsh|-tcsh|fish|-fish|login|nu|pwsh|ssh|mosh-client|sudo|su|docker|podman|kubectl)
      log "skip-shell$suffix" "pane shows '$pane_cmd', the agent is not in the foreground"; return 1 ;;
  esac
  # Optional allow list: stricter than the shell list above (covers ssh, editors, REPLs).
  if [ -n "${AGENT_PANE_COMMANDS:-}" ]; then
    case " $AGENT_PANE_COMMANDS " in
      *" $pane_cmd "*) ;;
      *) log "skip-pane-not-allowed$suffix" "pane shows '$pane_cmd'"; return 1 ;;
    esac
  fi
  if ! tmux_ask capture-pane -p -t "$PANE"; then
    log "skip-no-capture$suffix" "$WAKE_LINE"; return 1
  fi
  PANE_TEXT="$REPLY"
  if grep -qiE "$DIALOG_RE" <<<"$(printf '%s\n' "$PANE_TEXT" | tail -30)"; then
    log "skip-dialog$suffix" "a dialog or permission prompt is open, not confirming it for the owner"; return 1
  fi
}

# find_pane -- the pane of the agent goes to PANE, else the reason to WHY and WHY_DETAIL.
# "=" is an exact match: without it tmux takes "agent-old" when "agent" is not running.
# The colon is needed for pane commands, otherwise the name is looked up as a window.
PANE=""
find_pane() {
  local name="${SESSION#=}"
  if [ -z "$name" ] || [ -z "$TMUX_BIN" ]; then
    WHY="skip-config"; WHY_DETAIL="set TMUX_SESSION and install tmux"; return 1
  fi
  if ! tmux_ask has-session -t "=${name%%:*}"; then
    WHY="skip-no-session"; WHY_DETAIL="$WAKE_LINE"; return 1
  fi
  case "$name" in *:*) ;; *) name="$name:" ;; esac
  # One pane for the whole run: the name could lead to another one a second later.
  tmux_ask display-message -p -t "=$name" '#{pane_id}' || true
  PANE="$REPLY"
  if ! [[ "$PANE" =~ ^%[0-9]+$ ]]; then
    WHY="skip-no-pane"; WHY_DETAIL="tmux did not name the pane of '$SESSION'"; return 1
  fi
}

# commit_report <name> <id> <check> <epoch of the delivery> -- the gate remembers what was delivered.
# Until it does, the state stays "sent" and the next run with the same id tries again.
commit_report() {
  if run_limited /dev/null "$3" --commit "$2"; then
    printf '%s %s done\n' "$4" "$2" > "$STATE_DIR/event-wake-$1.lastwake"
  else
    log "commit-failed" "$3 --commit $2"
  fi
}

# delivered <name> <id> <check> <alert 0|1> <unsent file> -- right after Enter: save the id, then commit
delivered() {
  local now
  now="$(date +%s)"
  if [ "$4" = "1" ]; then
    echo "$now" > "$STATE_DIR/event-wake-$1.alerted"
    rm -f "$5"
    return 0
  fi
  printf '%s %s sent\n' "$now" "$2" > "$STATE_DIR/event-wake-$1.lastwake"
  rm -f "$5"
  commit_report "$1" "$2" "$3" "$now"
}

letters() { LC_ALL=C tr -cd 'A-Za-z0-9'; }

# finish_unsent -- a run that pasted and did not press Enter left a file here, maybe a run of another
# watcher. Its text may still wait in the input line, and a second paste would send both with one Enter.
# When the screen shows its last line (however it is wrapped) or a folded paste: press Enter, commit that
# very report and exit. Otherwise the line was cleared, and the report is made anew.
finish_unsent() {
  local file="$STATE_DIR/unsent-${PANE#%}" mark="" name="" id="" alert="" check="" bottom
  [ -f "$file" ] || return 0
  { read -r mark; read -r name; read -r id; read -r alert; read -r check; } < "$file" || true
  bottom="$(grep -v '^[[:space:]]*$' <<<"$PANE_TEXT" | tail -12 || true)"
  # An empty file: that run ended before it pasted anything.
  if [ -n "$mark" ] && { grep -qF -e "$(letters <<<"$mark")" <<<"$(letters <<<"$PANE_TEXT")" \
      || grep -qF -e '[Pasted text #' <<<"$bottom"; }; then
    tmux_do send-keys -t "$PANE" Enter
    if [ -n "$check" ]; then delivered "$name" "$id" "$check" "$alert" "$file"; else rm -f "$file"; fi
    log "wake-unsent" "sent the report that was waiting in the input line: $mark"
    exit 0
  fi
  rm -f "$file"
}

# enter_session -- alone in the session, its pane may be typed into, nothing waits in it; else log and exit
enter_session() {
  find_pane || { log "$WHY" "$WHY_DETAIL"; exit 0; }
  exec 9>>"$STATE_DIR/inject.flock"
  take_lock 9 10 "skip-busy" "another watcher is pasting into the session"
  pane_ready "" || exit 0
  finish_unsent
}

# First of all: a new check would replace the state that belongs to the waiting report.
WAKE_LINE=""
if [ "$DRY" != "1" ] && compgen -G "$STATE_DIR/unsent-*" >/dev/null && find_pane \
    && [ -f "$STATE_DIR/unsent-${PANE#%}" ]; then
  enter_session
  exec 9>&-
fi

# --- 2. Run the cheap gate -----------------------------------------------------
RC=0
OUT=""
if [ -x "$CHECK" ]; then
  OUT_FILE="$(mktemp "${TMPDIR:-/tmp}/event-wake.XXXXXX")"
  run_limited "$OUT_FILE" "$CHECK" || RC=$?
  OUT="$(LC_ALL=C tr -d '\000' < "$OUT_FILE")"
else
  RC=127
  OUT="check script is missing or not executable: $CHECK"
fi
# Control characters (ESC above all) could end the bracketed paste and type into the terminal.
OUT="$(printf '%s' "$OUT" | LC_ALL=C tr -d '\000-\010\013-\037\177')"
WAKE_LINE="$(grep -m1 '^WAKE:' <<<"$OUT" || true)"
ID="$(grep -m1 -E '^REPORT-ID: [0-9a-f]{8,64}$' <<<"$OUT" || true)"
ID="${ID#REPORT-ID: }"
OUT="$(grep -v '^REPORT-ID: ' <<<"$OUT" || true)"
if [ -n "$WAKE_LINE" ] && [ "${#OUT}" -gt "$REPORT_MAX" ]; then
  # Cut here, the lost part would still be committed as delivered.
  RC=1
  WAKE_LINE=""
  OUT="the report has ${#OUT} characters, REPORT_MAX is $REPORT_MAX"
fi

NOW="$(date +%s)"
ALERT=0

if [ "$DRY" != "1" ] && { [ "$RC" -eq 0 ] || [ -n "$WAKE_LINE" ]; }; then
  rm -f "$FAILS"
fi
if [ -z "$WAKE_LINE" ]; then
  if [ "$RC" -ne 0 ]; then
    log "skip-check-error" "rc=$RC $(printf '%s' "$OUT" | tail -1)"
  else
    log "quiet" "$(printf '%s' "$OUT" | tail -1)"
  fi
  if [ "$DRY" = "1" ]; then
    printf '=== DRY_RUN %s: quiet (rc=%s) ===\n%s\n' "$NAME" "$RC" "$OUT"
    exit 0
  fi
  [ "$RC" -ne 0 ] || exit 0

  # A broken check looks exactly like silence, so the agent has to hear about it.
  COUNT=$(($(read_number "$FAILS") + 1))
  echo "$COUNT" > "$FAILS"
  if [ "$COUNT" -lt "$ALERT_AFTER" ] || [ $((NOW - $(read_number "$ALERTED"))) -lt "$ALERT_EVERY_S" ]; then
    exit 0
  fi
  ALERT=1
  # Only our own words: the output of a broken check may hold anything, it stays in the log.
  WAKE_LINE="WAKE: ALERT the $NAME check failed $COUNT times in a row (exit code $RC), nothing is being watched"
  OUT="$WAKE_LINE"$'\n'"- details: the last lines of $LOG"
fi

# --- 3. The id and the prompt ---------------------------------------------------
if [ -z "$ID" ] || [ "$ALERT" = "1" ]; then
  ID="$( { echo "$WAKE_LINE"; grep '^- ' <<<"$OUT" || true; } | cksum | tr ' ' '-')"
fi
LAST_TS=0; LAST_ID=""; LAST_STATE=""
if [ -f "$LAST_WAKE" ]; then
  read -r LAST_TS LAST_ID LAST_STATE < "$LAST_WAKE" || true
  [[ "$LAST_TS" =~ ^[1-9][0-9]{0,11}$ ]] || LAST_TS=0
fi
# The same report once more after the pause is a reminder, not a second copy: it gets a name of its own.
ROUND=""
if [ "$LAST_ID" = "$ID" ]; then ROUND="-$LAST_TS"; fi
# The last line: the agent knows the report by it, and the next run looks for it when Enter was not pressed.
MARK="[event-wake $NAME id=$ID$ROUND]"
PROMPT="$(cat "$PROMPT_FILE")

Gate report:
$OUT
$MARK"

if [ "$DRY" = "1" ]; then
  printf '=== DRY_RUN %s: WOULD INJECT into %s ===\n%s\n=== end ===\n' "$NAME" "${SESSION:-<TMUX_SESSION not set>}" "$PROMPT"
  log "wake" "$WAKE_LINE"
  exit 0
fi

# --- 4. The same report is not sent twice --------------------------------------
if [ "$ALERT" = "0" ] && [ -n "$ROUND" ] && [ $((NOW - LAST_TS)) -lt $((REPEAT_MIN * 60)) ]; then
  log "skip-repeat" "$WAKE_LINE"
  # Sent, but the run ended before the gate remembered it.
  if [ "$LAST_STATE" = "sent" ]; then commit_report "$NAME" "$ID" "$CHECK" "$LAST_TS"; fi
  exit 0
fi

# --- 5. Inject via bracketed paste, then Enter ---------------------------------
enter_session
UNSENT="$STATE_DIR/unsent-${PANE#%}"
tmux_do load-buffer -b "watch-$NAME" - < <(exec 8>&- 9>&-; printf '%s' "$PROMPT")
printf '%s\n' "$MARK" "$NAME" "$ID" "$ALERT" "$CHECK" > "$UNSENT"
tmux_do paste-buffer -p -d -b "watch-$NAME" -t "$PANE"
sleep 1 8>&- 9>&-
# A dialog may have opened meanwhile, and Enter would confirm it. Not counted as a wake:
# the next run first finishes this one (finish_unsent).
pane_ready "-before-enter" || exit 0
tmux_do send-keys -t "$PANE" Enter
if [ "$ALERT" = "1" ]; then log "wake-alert" "$WAKE_LINE"; else log "wake" "$WAKE_LINE"; fi
# --- 6. The session got the work: save the id, let the gate advance its state ---
delivered "$NAME" "$ID" "$CHECK" "$ALERT" "$UNSENT"
