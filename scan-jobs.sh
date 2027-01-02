#!/usr/bin/env bash
# Start / stop the background network watch: a LaunchAgent that runs
# `netinv.py watch --email`, so new devices, changed ones and ones back after
# 30+ days away are emailed (other leaves and comebacks are only logged), as
# are the device monitors in engine/monitors.csv (offline too long, battery low).
# It starts at login and launchd restarts it if it dies.
#
# Usage:  ./scan-jobs.sh start [watch args]   (default: --interval 120 --no-router --email)
#         ./scan-jobs.sh stop                 (also stops a watch started by hand)
#         ./scan-jobs.sh restart [watch args]
#         ./scan-jobs.sh status
#         ./scan-jobs.sh logs                 (follow the log; Ctrl-C to quit)
#         ./scan-jobs.sh serve-start [args]   the dashboard as a LaunchAgent too
#                                             (default: --allow-write, this Mac only;
#                                             add --lan to let the LAN look, not edit)
#         ./scan-jobs.sh serve-stop | serve-status
#         ./scan-jobs.sh update               pull main (only a clean checkout on main)
#                                             and restart whichever jobs are running
#         ./scan-jobs.sh auto-update on|off|status   run `update` every night at 03:40
set -euo pipefail

ENGINE="$(cd "$(dirname "$0")/engine" && pwd)"
LABEL="com.netinventory.watch"
PLIST="$HOME/Library/LaunchAgents/$LABEL.plist"
LOG="$ENGINE/netinv-watch.log"
SERVE_LABEL="com.netinventory.serve"
SERVE_PLIST="$HOME/Library/LaunchAgents/$SERVE_LABEL.plist"
SERVE_LOG="$ENGINE/netinv-serve.log"
DOMAIN="gui/$(id -u)"
DEFAULT_ARGS=(--interval 120 --no-router --email)

python_bin() {
  for p in "$ENGINE/.venv/bin/python" "$ENGINE/../.venv/bin/python"; do
    [ -x "$p" ] && { echo "$p"; return; }
  done
  command -v python3
}

# PIDs of `netinv.py watch` running out of this engine dir (LaunchAgent or by hand)
watch_pids() {
  local pid
  # anchored on the interpreter, so a shell that merely launched it is left alone
  for pid in $(pgrep -f "^[^ ]*[Pp]ython[^ ]* netinv.py watch" || true); do
    if lsof -a -p "$pid" -d cwd -Fn 2>/dev/null | grep -qx "n$ENGINE"; then
      echo "$pid"
    fi
  done
}

loaded() { launchctl print "$DOMAIN/$LABEL" >/dev/null 2>&1; }

start() {
  local args=("$@")
  [ ${#args[@]} -eq 0 ] && args=("${DEFAULT_ARGS[@]}")
  stop quiet
  local py; py="$(python_bin)"
  write_agent "$LABEL" "$PLIST" "$LOG" "$py" netinv.py watch "${args[@]}"
  launchctl bootstrap "$DOMAIN" "$PLIST"
  echo "Started $LABEL: netinv.py watch ${args[*]}"
  echo "Log: $LOG"
}

# write_agent LABEL PLIST LOG PROGRAM ARGS...: a LaunchAgent that starts at
# login and is restarted if it dies.
# ProcessType Standard, not Background: macOS runs background jobs and all they
# start at the lowest priority, which doubled the time of the scan's nmap sweep
# (30 s instead of 14).
write_agent() {
  local label="$1" plist="$2" log="$3"; shift 3
  local argxml="" a
  for a in "$@"; do
    argxml+="    <string>$a</string>"$'\n'
  done
  mkdir -p "$(dirname "$plist")"
  cat > "$plist" <<EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key><string>$label</string>
  <key>ProgramArguments</key>
  <array>
$argxml  </array>
  <key>WorkingDirectory</key><string>$ENGINE</string>
  <key>EnvironmentVariables</key>
  <dict>
    <key>PATH</key><string>/opt/homebrew/bin:/opt/homebrew/sbin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin</string>
    <key>PYTHONUNBUFFERED</key><string>1</string>
  </dict>
  <key>RunAtLoad</key><true/>
  <key>KeepAlive</key><true/>
  <key>ThrottleInterval</key><integer>60</integer>
  <key>ProcessType</key><string>Standard</string>
  <key>StandardOutPath</key><string>$log</string>
  <key>StandardErrorPath</key><string>$log</string>
</dict>
</plist>
EOF
}

serve_loaded() { launchctl print "$DOMAIN/$SERVE_LABEL" >/dev/null 2>&1; }

UPDATE_LABEL="com.netinventory.update"
UPDATE_PLIST="$HOME/Library/LaunchAgents/$UPDATE_LABEL.plist"
UPDATE_LOG="$ENGINE/netinv-update.log"

# plist_args PLIST WORD: the ProgramArguments after WORD, one per line
plist_args() {
  "$(python_bin)" -c 'import plistlib,sys
a = plistlib.load(open(sys.argv[1], "rb"))["ProgramArguments"]
print("\n".join(a[a.index(sys.argv[2]) + 1:]))' "$1" "$2"
}

# Pull main and restart the jobs that are running, with the arguments they
# run with. Refuses a checkout that isn't a clean main, so it never touches
# work in progress.
update() {
  local repo branch before after
  repo="$(cd "$ENGINE/.." && pwd)"
  cd "$repo"
  echo "== $(date '+%Y-%m-%d %H:%M:%S') update $repo"
  branch="$(git symbolic-ref --short -q HEAD || true)"
  if [ "$branch" != main ]; then
    echo "Not updating: the checkout is on '${branch:-a detached HEAD}', not main."; return 1
  fi
  if ! git diff --quiet || ! git diff --cached --quiet; then
    echo "Not updating: the checkout has uncommitted changes."; return 1
  fi
  before="$(git rev-parse --short HEAD)"
  git fetch -q origin main
  if ! git merge -q --ff-only origin/main; then
    echo "Not updating: main has commits origin/main doesn't."; return 1
  fi
  after="$(git rev-parse --short HEAD)"
  [ "$before" = "$after" ] && echo "Code: $after (no change)" || echo "Code: $before -> $after"
  local args=() a
  if loaded && [ -f "$PLIST" ]; then
    while IFS= read -r a; do [ -n "$a" ] && args+=("$a"); done < <(plist_args "$PLIST" watch)
    start "${args[@]}"
  fi
  if serve_loaded && [ -f "$SERVE_PLIST" ]; then
    args=()
    while IFS= read -r a; do [ -n "$a" ] && args+=("$a"); done < <(plist_args "$SERVE_PLIST" serve)
    serve_start "${args[@]}"
  fi
}

auto_update() {
  case "${1:-status}" in
    on)
      launchctl bootout "$DOMAIN/$UPDATE_LABEL" 2>/dev/null || true
      cat > "$UPDATE_PLIST" <<EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key><string>$UPDATE_LABEL</string>
  <key>ProgramArguments</key>
  <array><string>/bin/bash</string><string>$ENGINE/../scan-jobs.sh</string><string>update</string></array>
  <key>EnvironmentVariables</key>
  <dict><key>PATH</key><string>/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin</string></dict>
  <key>StartCalendarInterval</key><dict><key>Hour</key><integer>3</integer><key>Minute</key><integer>40</integer></dict>
  <key>ProcessType</key><string>Background</string>
  <key>StandardOutPath</key><string>$UPDATE_LOG</string>
  <key>StandardErrorPath</key><string>$UPDATE_LOG</string>
</dict>
</plist>
EOF
      launchctl bootstrap "$DOMAIN" "$UPDATE_PLIST"
      echo "Nightly update on (03:40). Log: $UPDATE_LOG" ;;
    off)
      launchctl bootout "$DOMAIN/$UPDATE_LABEL" 2>/dev/null || true
      rm -f "$UPDATE_PLIST"
      echo "Nightly update off." ;;
    *)
      if launchctl print "$DOMAIN/$UPDATE_LABEL" >/dev/null 2>&1; then echo "Nightly update: on (03:40)"; else echo "Nightly update: off"; fi
      [ -f "$UPDATE_LOG" ] && tail -n 4 "$UPDATE_LOG"
      return 0 ;;
  esac
}

serve_start() {
  local args=("$@") py; py="$(python_bin)"
  # Edits come from this Mac only (other devices can look, never edit);
  # family members edit on net.aspl.net, and sync brings the change here.
  [ ${#args[@]} -eq 0 ] && args=(--allow-write)
  serve_stop quiet
  write_agent "$SERVE_LABEL" "$SERVE_PLIST" "$SERVE_LOG" "$py" netinv.py serve "${args[@]}"
  launchctl bootstrap "$DOMAIN" "$SERVE_PLIST"
  echo "Started $SERVE_LABEL: netinv.py serve ${args[*]}"
  echo "Log: $SERVE_LOG"
}

serve_stop() {
  if serve_loaded; then
    launchctl bootout "$DOMAIN/$SERVE_LABEL" 2>/dev/null || true
    [ "${1:-}" = quiet ] || echo "Stopped the dashboard."
  elif [ "${1:-}" != quiet ]; then
    echo "The dashboard LaunchAgent wasn't running."
  fi
}

serve_status() {
  if serve_loaded; then echo "LaunchAgent $SERVE_LABEL: loaded"; else echo "LaunchAgent $SERVE_LABEL: not loaded"; fi
  [ -f "$SERVE_LOG" ] && { echo "--- last lines of $SERVE_LOG"; tail -n 6 "$SERVE_LOG"; }
  return 0
}

stop() {
  local was=""
  if loaded; then
    launchctl bootout "$DOMAIN/$LABEL" 2>/dev/null || true
    was=1
  fi
  local pids; pids="$(watch_pids)"
  if [ -n "$pids" ]; then
    # shellcheck disable=SC2086
    kill $pids 2>/dev/null || true
    was=1
  fi
  [ "${1:-}" = quiet ] && return 0
  if [ -n "$was" ]; then echo "Stopped the network watch."; else echo "No network watch was running."; fi
}

status() {
  if loaded; then
    echo "LaunchAgent $LABEL: loaded"
  else
    echo "LaunchAgent $LABEL: not loaded"
  fi
  local pids; pids="$(watch_pids)"
  if [ -n "$pids" ]; then
    local pid
    for pid in $pids; do ps -o pid=,etime=,command= -p "$pid"; done
  else
    echo "No netinv.py watch is running from $ENGINE"
  fi
  if [ -f "$LOG" ]; then
    echo "--- last lines of $LOG"
    tail -n 5 "$LOG"
  fi
}

case "${1:-}" in
  start)   shift; start "$@" ;;
  stop)    stop ;;
  restart) shift; start "$@" ;;
  status)  status ;;
  logs)    touch "$LOG"; tail -f "$LOG" ;;
  serve-start|serve-restart) shift; serve_start "$@" ;;
  serve-stop)   serve_stop ;;
  serve-status) serve_status ;;
  update)  update ;;
  auto-update) shift; auto_update "$@" ;;
  *)       sed -n '2,19p' "$0" | sed 's/^# \{0,1\}//'; exit 1 ;;
esac
