#!/usr/bin/env bash
# Local read-only analysis UI (Flask): pick a chat + mode, see a rendered report.
# Reads the snapshot mode=ro; binds loopback only; no write or send path.
set -euo pipefail
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
if [ ! -f "$ROOT/snapshot/messages_snapshot.db" ]; then
  echo "ERROR: snapshot missing. Run analysis/make_snapshot.sh first." >&2
  exit 1
fi
PY="$ROOT/.venv/bin/python"; [ -x "$PY" ] || PY="python3"
echo "Analysis UI at http://127.0.0.1:8002  (Datasette browse: ./viewer/serve.sh -> :8001)"
exec "$PY" "$ROOT/viewer/app.py"
