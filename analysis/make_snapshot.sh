#!/usr/bin/env bash
# Rebuild the read-only analysis snapshot from the live bridge DB.
#
# Steps: VACUUM INTO a clean copy -> build an FTS5 search index -> chmod 0444.
# This is the ONLY supported way to refresh the analysis dataset. Never analyse
# the live DB, and never the reverse (analysis never writes the live DB).
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
LIVE="$ROOT/ingest/whatsapp-mcp/whatsapp-bridge/store/messages.db"
SNAP="$ROOT/snapshot/messages_snapshot.db"

if [ ! -f "$LIVE" ]; then
  echo "ERROR: live DB not found at $LIVE (run the bridge first)" >&2
  exit 1
fi

# Remove any previous snapshot (it is 0444; the dir is writable so rm -f works).
rm -f "$SNAP"

# Transactionally-consistent clean copy of the live DB.
sqlite3 "$LIVE" "VACUUM INTO '$SNAP'"

# Build the FTS5 index inside the snapshot while it is still writable.
# External-content, keyed on messages.rowid: this lets Datasette (and any
# rowid-join consumer) wire its search box to the messages table correctly.
# No triggers needed: the snapshot is immutable and fully regenerated each
# refresh, so the index can never drift from its content table.
sqlite3 "$SNAP" <<'SQL'
DROP TABLE IF EXISTS messages_fts;
CREATE VIRTUAL TABLE messages_fts USING fts5(
  content,
  content='messages',
  content_rowid='rowid'
);
INSERT INTO messages_fts(rowid, content)
  SELECT rowid, content
  FROM messages
  WHERE content IS NOT NULL AND content != '';
SQL

# Lock it: the analysis plane cannot mutate the snapshot.
chmod 0444 "$SNAP"

echo "Snapshot rebuilt: $SNAP"
sqlite3 -column -header "file:$SNAP?mode=ro" \
  "SELECT (SELECT COUNT(*) FROM chats) AS chats,
          (SELECT COUNT(*) FROM messages) AS messages,
          (SELECT COUNT(*) FROM messages_fts) AS indexed;"
