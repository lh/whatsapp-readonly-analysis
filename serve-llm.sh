#!/usr/bin/env bash
# Start the local model server (llama.cpp) for analysis. Loopback only, no telemetry,
# no outbound network. Run it in its own terminal; Ctrl-C to stop. Config (model path,
# context) comes from analysis/.wa-env, written by setup.sh.
set -euo pipefail
ROOT="$(cd "$(dirname "$0")" && pwd)"
[ -f "$ROOT/analysis/.wa-env" ] && . "$ROOT/analysis/.wa-env"
: "${WA_LLM_GGUF:?No model configured. Run ./setup.sh first.}"
: "${WA_NUM_CTX:=32768}"

have() { command -v "$1" >/dev/null 2>&1; }
have llama-server || { echo "llama-server not found. Install llama.cpp (brew install llama.cpp) and re-run." >&2; exit 1; }
[ -f "$WA_LLM_GGUF" ] || { echo "Model GGUF missing at $WA_LLM_GGUF — re-run ./setup.sh." >&2; exit 1; }

echo "Serving $(basename "$WA_LLM_GGUF") on http://127.0.0.1:8083  (context $WA_NUM_CTX, loopback only)"
# -ngl 99: offload all layers to the GPU (Metal on Apple Silicon). --host 127.0.0.1: never
# exposed off-box. Context is fixed here so transcripts are never silently truncated.
exec llama-server -m "$WA_LLM_GGUF" -c "$WA_NUM_CTX" -ngl 99 --host 127.0.0.1 --port 8083
