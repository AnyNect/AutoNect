#!/usr/bin/env bash
# Restart AutoNect in place (detached) and record a full status report.
#
# Why this exists: a restart kills the server that hosts the command's own
# output, so the outcome can NOT come back in the same command block. This
# script writes a complete report to $STATUS once the new server is healthy.
# Read it next with scripts/restart-status.sh (or: cat $STATUS).
#
# Env overrides: AUTONECT_PORT (8000), AUTONECT_HOST (0.0.0.0),
#   AUTONECT_PROFILE (browser profile dir; also scopes which Thorium is
#   killed, so restarting :9000 never touches :8000's browser).
set -u

APPDIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
PORT="${AUTONECT_PORT:-8000}"
HOST="${AUTONECT_HOST:-0.0.0.0}"
PROFILE="${AUTONECT_PROFILE:-$HOME/.autonect/browser-profile}"
LOG="${AUTONECT_LIVE_LOG:-/tmp/autonect-live.log}"
RESTART_LOG="${AUTONECT_RESTART_LOG:-/tmp/autonect-restart.log}"
STATUS="${AUTONECT_STATUS:-/tmp/autonect-restart-status.txt}"
BIN="$APPDIR/.venv/bin/AutoNect"

SCHEME="http"; CERT_ARGS=()
if [ -f "$APPDIR/certs/autonect-cert.pem" ] && [ -f "$APPDIR/certs/autonect-key.pem" ]; then
    SCHEME="https"
    CERT_ARGS=(--ssl-certfile "$APPDIR/certs/autonect-cert.pem" --ssl-keyfile "$APPDIR/certs/autonect-key.pem")
fi
CURL="curl -sk -m 2"

# ---- Stage 1: not detached -> re-exec detached, return immediately ----
if [ "${AUTONECT_RESTART_DETACHED:-}" != "1" ]; then
    AUTONECT_RESTART_DETACHED=1 \
    AUTONECT_PORT="$PORT" AUTONECT_HOST="$HOST" AUTONECT_PROFILE="$PROFILE" \
    AUTONECT_LIVE_LOG="$LOG" AUTONECT_RESTART_LOG="$RESTART_LOG" AUTONECT_STATUS="$STATUS" \
        setsid nohup "$0" "$@" > "$RESTART_LOG" 2>&1 < /dev/null &
    disown 2>/dev/null || true
    echo "AutoNect restart launched (detached) on :$PORT."
    echo "Report will be written to: $STATUS"
    echo "Read it next with:         $APPDIR/restart-status.sh"
    exit 0
fi

# ---- Stage 2: detached. ----
sleep 2
{
echo "=== restart starting $(date '+%F %T') ==="
echo "Stopping AutoNect on :$PORT..."
# Port-scoped stop: kill ONLY the listener on THIS port. A global
# pkill -f AutoNect matches sibling instances on other ports too, so a
# :9000 restart would take down a running :8000 (this closed the
# operator's own session on 2026-12-09). Scope to the port.
_PORT_PIDS="$(lsof -t -i:$PORT -sTCP:LISTEN 2>/dev/null || true)"
if [ -n "$_PORT_PIDS" ]; then kill $_PORT_PIDS 2>/dev/null; fi
# Kill only the Thorium bound to THIS profile (anchored so browser-profile
# does not also match browser-profile-9000).
if [ -n "$PROFILE" ]; then
    pkill -f -- "--user-data-dir=${PROFILE}( |$)" 2>/dev/null
fi
for _ in $(seq 1 20); do
    lsof -i :$PORT -sTCP:LISTEN >/dev/null 2>&1 || break
    sleep 0.5
done
LEFT="$(lsof -t -i:$PORT 2>/dev/null || true)"
if [ -n "$LEFT" ]; then kill -9 $LEFT 2>/dev/null; sleep 1; fi
sleep 1
echo "Starting AutoNect..."
cd "$APPDIR" || { echo "cd failed"; exit 1; }
if [ -n "$PROFILE" ]; then
    AUTONECT_PROFILE="$PROFILE" AUTONECT_STATUS="$STATUS" \
        setsid "$BIN" start --host "$HOST" --port "$PORT" "${CERT_ARGS[@]}" \
        > "$LOG" 2>&1 < /dev/null &
else
    AUTONECT_STATUS="$STATUS" \
        setsid "$BIN" start --host "$HOST" --port "$PORT" "${CERT_ARGS[@]}" \
        > "$LOG" 2>&1 < /dev/null &
fi
} >> "$RESTART_LOG" 2>&1

# ── Event-driven readiness ──────────────────────────────────────
# Block until the server logs "DeepSeek provider connected" (tail -F
# waits on inotify internally; grep -m1 returns on the first match;
# timeout 120 bounds the wait). No sleep-poll loop.
UP=0
# The start command above truncated "$LOG" (`> "$LOG"`), so reading it
# from the beginning is race-free: tail -n +1 -F emits everything
# already written AND blocks for new writes (inotify under the hood).
# grep -m1 -q returns on the first match; timeout bounds the wait.
# No sleep-poll.
if timeout 120 stdbuf -oL -eL tail -n +1 -F "$LOG" 2>/dev/null | grep -m1 -qiE "(deepseek|gemini) provider connected"; then
    UP=1
else
    UP=0
fi

PID="$(lsof -t -i:$PORT 2>/dev/null | head -n1)"
SERVED="$($CURL "$SCHEME://127.0.0.1:$PORT/" 2>/dev/null | grep -o 'script.js?v=[0-9]*' | head -1)"
GIT="$(git -C "$APPDIR" log --oneline -1 2>/dev/null)"

{
echo "=== AutoNect restart report $(date '+%F %T') ==="
if [ "$UP" = 1 ]; then echo "RESULT: UP (event: DeepSeek connected)"; else echo "RESULT: FAILED - not ready within the wait window"; fi
echo "PORT:   $PORT"
echo "URL:    $SCHEME://127.0.0.1:$PORT"
echo "PID:    ${PID:-none}"
echo "GIT:    ${GIT:-unknown}"
echo "SERVED: ${SERVED:-unknown}"
echo "--- last 20 lines of live log ---"
tail -n 20 "$LOG" 2>/dev/null
} | tee -a "$RESTART_LOG" > "$STATUS"

# ── PUSH the report to the running server, which fans it out over
#    /ws/events to any connected UI (event, not poll). Best-effort.
if [ "$UP" = 1 ]; then
    python3 - "$SCHEME://127.0.0.1:$PORT/api/restart-report/publish" "$STATUS" << 'PY' 2>/dev/null || true
import json, ssl, sys, urllib.request
url, path = sys.argv[1], sys.argv[2]
try:
    body = json.dumps({"content": open(path, encoding="utf-8").read()}).encode()
    ctx = ssl._create_unverified_context()
    req = urllib.request.Request(url, data=body, headers={"Content-Type": "application/json"})
    urllib.request.urlopen(req, context=ctx, timeout=5)
except Exception:
    pass
PY
fi

[ "$UP" = 1 ] && exit 0 || exit 1
