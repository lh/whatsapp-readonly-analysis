#!/usr/bin/env bash
# Local read-only analysis UI (Flask): pick a chat + mode, see a rendered report.
# Reads the snapshot mode=ro; binds loopback only; no write or send path.
set -euo pipefail
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
if [ ! -f "$ROOT/snapshot/messages_snapshot.db" ]; then
  echo "ERROR: snapshot missing. Run analysis/make_snapshot.sh first." >&2
  exit 1
fi
# Point the UI at the local model server and apply model settings (backend URL, reasoning
# off). Written by setup.sh; harmless if absent (synthesize.py falls back to its defaults).
[ -f "$ROOT/analysis/.wa-env" ] && . "$ROOT/analysis/.wa-env"
PY="$ROOT/.venv/bin/python"; [ -x "$PY" ] || PY="python3"
if ! curl -s --max-time 2 "${WA_BACKEND_URL:-http://127.0.0.1:8083/v1}/models" >/dev/null 2>&1; then
  echo "WARNING: model server not reachable at ${WA_BACKEND_URL:-http://127.0.0.1:8083/v1}." >&2
  echo "         Start it first:  ./serve-llm.sh   (in its own terminal)" >&2
fi
echo "Analysis UI at http://127.0.0.1:8002  (Datasette browse: ./viewer/serve.sh -> :8001)"
exec "$PY" "$ROOT/viewer/app.py"
