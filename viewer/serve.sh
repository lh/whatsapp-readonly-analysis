#!/usr/bin/env bash
# Local read-only viewer over the snapshot, via Datasette.
#
# -i/--immutable opens the DB read-only (no writes, ever) and the snapshot is
# 0444 regardless. Bound to loopback only (air gap). Browse chats/messages, run
# SQL, and use the search box (wired to messages via the external-content FTS).
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
SNAP="$ROOT/snapshot/messages_snapshot.db"

if [ ! -f "$SNAP" ]; then
  echo "ERROR: snapshot missing. Run analysis/make_snapshot.sh first." >&2
  exit 1
fi

DS="$ROOT/.venv/bin/datasette"; [ -x "$DS" ] || DS="datasette"
echo "Serving $SNAP (read-only) at http://127.0.0.1:8001"
exec "$DS" -i "$SNAP" -m "$ROOT/viewer/metadata.json" -h 127.0.0.1 -p 8001 "$@"
