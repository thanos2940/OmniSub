#!/bin/sh
# Omnisub's container entrypoint (tini runs it as PID 1's child).
#  - As root: hands /config to PUID:PGID, clears the lock of a server that was killed, then runs itself again
#    as that user (gosu), so the subtitles Omnisub writes next to your videos belong to your media user.
#  - As that user: runs the server with UMASK and starts it again when it asks for a restart (exit code 42:
#    System > Restart, a changed URL base). docker stop's SIGTERM is passed on so the server shuts down cleanly.
set -eu

DATA="${OMNISUB_DATA_DIR:-/config}"
PORT="${PORT:-2945}"

# OMNISUB_USER_SET marks the second run: with PUID=0 the server stays root, and without the mark the root branch
# would hand over to "root" again and again, so the server never started.
if [ "$(id -u)" = "0" ] && [ -z "${OMNISUB_USER_SET:-}" ]; then
    PUID="${PUID:-1000}"
    PGID="${PGID:-1000}"
    mkdir -p "$DATA" "$DATA/home" "$DATA/cache"
    # Only what is not theirs yet. A folder shared from Windows or a network share may refuse; that is fine.
    if ! find "$DATA" \( ! -user "$PUID" -o ! -group "$PGID" \) -exec chown "$PUID:$PGID" {} + 2>/dev/null; then
        echo "omnisub: could not give $DATA to $PUID:$PGID (a Windows or network folder?); carrying on."
    fi
    # No other server can be using this folder from inside this container: a lock left behind is stale.
    rm -f "$DATA/omnisub_server.lock" "$DATA/ombisub_server.lock"
    if [ "$PUID" = "0" ]; then
        echo "omnisub: PUID is 0, so Omnisub runs as root. Set PUID and PGID to the user that owns your media instead."
    fi
    export OMNISUB_USER_SET=1
    exec gosu "$PUID:$PGID" "$0" "$@"
fi

umask "${UMASK:-002}"
echo "omnisub: starting as uid $(id -u) gid $(id -g), umask $(umask), data in $DATA, port $PORT"

child=""
stopping=0
trap 'stopping=1; [ -n "$child" ] && kill -TERM "$child" 2>/dev/null' TERM INT

while :; do
    python /app/backend/run_server.py --host 0.0.0.0 --port "$PORT" --data-dir "$DATA" &
    child=$!
    code=0
    wait "$child" || code=$?
    while kill -0 "$child" 2>/dev/null; do   # interrupted by the trap: wait for the server to finish
        code=0
        wait "$child" || code=$?
    done
    child=""
    if [ "$stopping" = "1" ]; then
        exit 0
    fi
    if [ "$code" -ne 42 ]; then
        exit "$code"
    fi
    echo "omnisub: restarting"
done
