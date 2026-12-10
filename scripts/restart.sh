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
LOG="${AUTONECT_LIVE_LOG:-$HOME/.local/state/autonect/live.log}"
RESTART_LOG="${AUTONECT_RESTART_LOG:-$HOME/.local/state/autonect/restart.log}"
STATUS="${AUTONECT_STATUS:-$HOME/.local/state/autonect/restart-status.txt}"
BIN="$APPDIR/.venv/bin/AutoNect"

# Scheme: HTTP by default. TLS is OPT-IN via AUTONECT_SSL=1. A leftover
# cert pair used to flip every restart to HTTPS while the user opened
# http://...:8000 and saw no UI (2026-12-10). Never change the scheme
# behind the operator's back.
SCHEME="http"; CERT_ARGS=()
if [ "${AUTONECT_SSL:-0}" = "1" ] && [ -f "$APPDIR/certs/autonect-cert.pem" ] && [ -f "$APPDIR/certs/autonect-key.pem" ]; then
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
# Port-scoped stop via the shared stop.sh. Kills only THIS port's
# listener and THIS profile's Thorium, escalates TERM -> KILL, VERIFIES
# the port is free, and clears stale SingletonLock files. That last part
# is the 2026-12-10 fix: a killed Thorium leaves its profile lock behind,
# the new browser cannot take the profile, "provider connected" never
# prints, and every restart reported FAILED while the server was up.
if ! "$APPDIR/scripts/stop.sh" --quiet --port "$PORT" ${PROFILE:+--profile "$PROFILE"}; then
    echo "stop.sh could not free port $PORT; aborting restart."
    exit 1
fi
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
    UP=1; READY_KIND="event: provider connected"
else
    UP=0; READY_KIND="not ready within the wait window"
fi
# Fallback: a server that answers on EITHER scheme is UP even if the
# provider event never printed (e.g. a login screen). Probe both and
# report the scheme that actually answered, so the operator is never
# told https when the server is http (or vice versa).
if [ "$UP" != 1 ]; then
    for _s in "$SCHEME" http https; do
        if $CURL "$_s://127.0.0.1:$PORT/" 2>/dev/null | grep -q "<title>"; then
            SCHEME="$_s"; UP=1
            READY_KIND="probe: server answers on $_s (provider event missing)"
            break
        fi
    done
fi

PID="$(lsof -t -i:$PORT 2>/dev/null | head -n1)"
SERVED="$($CURL "$SCHEME://127.0.0.1:$PORT/" 2>/dev/null | grep -o 'script.js?v=[0-9]*' | head -1)"
GIT="$(git -C "$APPDIR" log --oneline -1 2>/dev/null)"

{
echo "=== AutoNect restart report $(date '+%F %T') ==="
if [ "$UP" = 1 ]; then echo "RESULT: UP (${READY_KIND})"; else echo "RESULT: FAILED - ${READY_KIND}"; fi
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
