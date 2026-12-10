#!/usr/bin/env bash
# stop.sh — kill AutoNect instances and their browser children, then clear
# stale profile locks. Escalates TERM -> KILL and VERIFIES the port is free.
#   stop.sh                      kill EVERY instance of this tree ("Kill All")
#   stop.sh --port N --profile D kill only that port + that Thorium profile
#   --quiet suppresses progress lines. Exit 0 = all targets gone.
set -u
APPDIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
PORT=""; PROFILE=""; QUIET=0
while [ $# -gt 0 ]; do case "$1" in
  --port) PORT="$2"; shift 2;; --profile) PROFILE="$2"; shift 2;;
  --quiet) QUIET=1; shift;; *) shift;; esac; done
say(){ [ "$QUIET" = 1 ] || echo "$@"; }

targets(){
  local p
  if [ -n "$PORT" ]; then
    p="$(lsof -t -iTCP:"$PORT" -sTCP:LISTEN 2>/dev/null || true)"
    [ -n "$p" ] && echo $p
  else
    pgrep -f -- "$APPDIR/.venv/bin/AutoNect" 2>/dev/null || true
  fi
  if [ -n "$PROFILE" ]; then
    pgrep -f -- "--user-data-dir=${PROFILE}" 2>/dev/null || true
  else
    pgrep -f -- "--user-data-dir=$HOME/.autonect/browser-profile" 2>/dev/null || true
  fi
  pgrep -f -- "patchright/driver/package/cli.js" 2>/dev/null || true
}

PIDS="$(targets | sort -u | tr '\n' ' ')"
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
