#!/bin/sh
# Runs the app as an ordinary user (PUID/PGID, default 1000) instead of root, so downloaded
# music on your computer is owned by you. Makes sure that user can write to /data and /music
# first: Docker creates a missing ./music folder as root.
set -e
PUID="${PUID:-1000}"
PGID="${PGID:-1000}"

if [ "$(id -u)" = "0" ]; then
  mkdir -p /data/home /music
  # Top level only (not recursive): fast even with a big music library.
  chown "$PUID:$PGID" /data /data/home /music 2>/dev/null || true
  chown -R "$PUID:$PGID" /data/home 2>/dev/null || true
  exec setpriv --reuid="$PUID" --regid="$PGID" --clear-groups -- "$@"
fi
exec "$@"
