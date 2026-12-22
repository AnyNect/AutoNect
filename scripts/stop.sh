#!/usr/bin/env bash
# stop.sh — kill AutoNect instances and their browser children, then clear
# stale profile locks. Escalates TERM -> KILL and VERIFIES the port is free.
#   stop.sh                      kill EVERY instance of this tree ("Kill All")
#   stop.sh --port N --profile D kill only that port + that Thorium profile
#   --quiet suppresses progress lines. Exit 0 = all targets gone.
set -u
APPDIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
PORT=""; PROFILE=""; QUIET=0; DRYRUN=0
while [ $# -gt 0 ]; do case "$1" in
  --port) PORT="$2"; shift 2;; --profile) PROFILE="$2"; shift 2;;
  --quiet) QUIET=1; shift;; --dry-run) DRYRUN=1; shift;; *) shift;; esac; done
say(){ [ "$QUIET" = 1 ] || echo "$@"; }

targets(){
  # SCOPED (a port was given): only that port's listener + its own child
  # tree. No global profile/patchright match -- an unanchored
  # "browser-profile" substring also matches browser-profile-9000 and
  # would kill sibling instances (the 2026-12-10 stacking bug).
  if [ -n "$PORT" ]; then
    local root pids
    root="$(lsof -t -iTCP:"$PORT" -sTCP:LISTEN 2>/dev/null | head -n1 || true)"
    [ -n "$root" ] && echo "$root"
    if [ -n "$root" ]; then
      pids="$(ps -o pid= --ppid "$root" 2>/dev/null | tr -s ' ' '\n' | grep -E '^[0-9]+$' || true)"
      [ -n "$pids" ] && echo "$pids"
    fi
    if [ -n "$PROFILE" ]; then
      pgrep -f -- "--user-data-dir=${PROFILE}( |$)" 2>/dev/null || true
    fi
    return
  fi
  # KILL-ALL (no port): every AutoNect app process, every autonect profile's
  # Thorium, and every patchright driver.
  pgrep -f -- "$APPDIR/.venv/bin/AutoNect" 2>/dev/null || true
  # The App Tests copy is a separate tree (Desktop/Projects/App Tests/AutoNect);
  # "Kill All" must reach it too (it runs on :9000 with browser-profile-9000).
  pgrep -f -- "Desktop/Projects/App Tests/AutoNect/.venv/bin/AutoNect" 2>/dev/null || true
  pgrep -f -- "--user-data-dir=$HOME/.autonect/browser-profile" 2>/dev/null || true
  pgrep -f -- "patchright/driver/package/cli.js" 2>/dev/null || true
}

PIDS="$(targets | sort -u | tr '\n' ' ')"
if [ "$DRYRUN" = 1 ]; then
  echo "DRY-RUN targets: ${PIDS:-none}"
  for d in "$HOME"/.autonect/browser-profile*; do
    [ -d "$d" ] || continue
    if pgrep -f -- "--user-data-dir=$d( |\$)" >/dev/null 2>&1; then
      echo "lock $d: OWNER ALIVE (would keep)"
    else
      echo "lock $d: no owner (would clear Singleton*)"
    fi
  done
  exit 0
fi
if [ -z "${PIDS// /}" ]; then say "Nothing to stop."; else
  say "Stopping: $PIDS"
  kill $PIDS 2>/dev/null || true
  for _ in $(seq 1 20); do [ -z "$(targets)" ] && break; sleep 0.5; done
  LEFT="$(targets | sort -u | tr '\n' ' ')"
  if [ -n "${LEFT// /}" ]; then say "SIGKILL: $LEFT"; kill -9 $LEFT 2>/dev/null || true; sleep 1; fi
fi

# Clear stale Chromium locks (exact names, only when no live owner remains).
shopt -s nullglob
for d in "$HOME"/.autonect/browser-profile*; do
  [ -d "$d" ] || continue
  if pgrep -f -- "--user-data-dir=$d( |\$)" >/dev/null 2>&1; then continue; fi
  for lock in SingletonLock SingletonSocket SingletonCookie; do
    [ -e "$d/$lock" ] || [ -L "$d/$lock" ] || continue
    unlink "$d/$lock" 2>/dev/null || true
  done
  say "Cleared locks in $d"
done

if [ -n "$PORT" ]; then
  if lsof -t -iTCP:"$PORT" -sTCP:LISTEN >/dev/null 2>&1; then
    say "FAILED: port $PORT still held."; exit 1
  fi
  say "Port $PORT is free."
fi
say "Done."
exit 0
