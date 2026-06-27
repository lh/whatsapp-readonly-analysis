#!/usr/bin/env bash
# Onboarding for WhatsApp read-only analysis.
# Safe to re-run: each step checks what's already done. Prompts before installing
# anything; never uses sudo without asking. The QR step is human-only by design.
set -uo pipefail

ROOT="$(cd "$(dirname "$0")" && pwd)"
BRIDGE_REPO="https://github.com/lh/whatsapp-mcp-readonly.git"
BRIDGE_DIR="$ROOT/ingest/whatsapp-mcp"
LIVE_DB="$BRIDGE_DIR/whatsapp-bridge/store/messages.db"
MODELS="$ROOT/models/gguf"
OS="$(uname -s)"

say()  { printf "\n\033[1;36m==>\033[0m %s\n" "$*"; }
ok()   { printf "   \033[32mok\033[0m  %s\n" "$*"; }
warn() { printf "   \033[33m!\033[0m   %s\n" "$*"; }
die()  { printf "\n\033[31mError:\033[0m %s\n" "$*"; exit 1; }
ask()  { local a; read -rp "   $1 [y/N] " a; [[ "$a" == [yY]* ]]; }
have() { command -v "$1" >/dev/null 2>&1; }

brew_install() {  # brew_install <cmd> <formula>
  if [[ "$OS" == "Darwin" ]] && have brew && ask "Install $2 with Homebrew?"; then
    brew install "$2" || die "brew install $2 failed"
  else
    die "$1 is required. Install $2 and re-run ./setup.sh"
  fi
}

require() {  # require <cmd> <formula> <hint>
  if have "$1"; then ok "$1 found"; else
    warn "$1 not found. $3"
    brew_install "$1" "$2"
  fi
}

say "WhatsApp read-only analysis — setup"
echo "   This is read-only: nothing here can send a WhatsApp message or leave your machine."
echo "   You'll link a companion device by scanning a QR, then analyse locally with a model"
echo "   served by llama.cpp (a lean, offline, no-telemetry runtime)."

# ---- 1. Prerequisites -------------------------------------------------------
say "Checking prerequisites"
if [[ "$OS" == "Darwin" ]] && ! have brew; then
  warn "Homebrew not found — it's the easiest way to install prerequisites on macOS."
  echo "   Install it from https://brew.sh then re-run ./setup.sh"
fi
if [[ "$OS" == "Darwin" ]] && ! xcode-select -p >/dev/null 2>&1; then
  warn "Xcode Command Line Tools (C compiler) are needed to build the bridge."
  if ask "Run 'xcode-select --install' now? A GUI installer will open."; then
    xcode-select --install || true
    die "Finish the Command Line Tools install, then re-run ./setup.sh"
  else
    die "Install them with: xcode-select --install"
  fi
else
  [[ "$OS" == "Darwin" ]] && ok "Xcode Command Line Tools present"
fi
require git    git    "Needed to fetch the read-only bridge."
require go     go     "Needed to build the bridge (https://go.dev/dl)."
require python3 python "Python 3.11+ required."
require sqlite3 sqlite "SQLite CLI required."

# ---- 2. Local model runtime (llama.cpp) ------------------------------------
say "Local model runtime (llama.cpp)"
if have llama-server; then ok "llama-server found"
else
  if [[ "$OS" == "Darwin" ]]; then brew_install llama-server llama.cpp
  else die "Install llama.cpp (provides 'llama-server') from https://github.com/ggml-org/llama.cpp then re-run."; fi
fi

# ---- 3. Python environment --------------------------------------------------
say "Python environment"
if [[ ! -x "$ROOT/.venv/bin/python" ]]; then python3 -m venv "$ROOT/.venv" || die "venv creation failed"; fi
"$ROOT/.venv/bin/python" -m pip install --quiet --upgrade pip
"$ROOT/.venv/bin/pip" install --quiet flask markdown datasette "huggingface_hub[cli]" \
  || die "pip install failed"
ok "flask, markdown, datasette, huggingface_hub installed in ./.venv"
HF="$ROOT/.venv/bin/hf"; [[ -x "$HF" ]] || HF="$ROOT/.venv/bin/huggingface-cli"

# ---- 4. Pick + download a model GGUF by RAM --------------------------------
say "Choosing a model for your hardware"
if [[ "$OS" == "Darwin" ]]; then RAM_GB=$(( $(sysctl -n hw.memsize) / 1024 / 1024 / 1024 ))
else RAM_GB=$(( $(awk '/MemTotal/{print $2}' /proc/meminfo) / 1024 / 1024 )); fi
echo "   Detected ~${RAM_GB} GB RAM."
# Google's official QAT (quantisation-aware-trained) int4 GGUFs — best quality per byte.
if   (( RAM_GB >= 32 )); then HF_REPO="google/gemma-4-26B-A4B-it-qat-q4_0-gguf"; note="(~15 GB, best quality)"
elif (( RAM_GB >= 16 )); then HF_REPO="google/gemma-4-12B-it-qat-q4_0-gguf";     note="(~7 GB, fits 16 GB)"
else                          HF_REPO="google/gemma-4-E4B-it-qat-q4_0-gguf";     note="(~3 GB, for <16 GB; lower quality)"; fi
echo "   Recommended: $HF_REPO $note"
if ! ask "Download this model?"; then read -rp "   Enter a Hugging Face GGUF repo to use instead: " HF_REPO; fi

mkdir -p "$MODELS"
# --include "*.gguf" --exclude "*mmproj*" pulls only the text weights, skipping the
# multimodal vision projector we don't use.
"$HF" download "$HF_REPO" --include "*.gguf" --exclude "*mmproj*" --local-dir "$MODELS" \
  || die "Model download failed. Check the repo name and your network, then re-run."
GGUF="$(find "$MODELS" -name '*.gguf' ! -name '*mmproj*' | head -n1)"
[[ -n "$GGUF" ]] || die "No GGUF found under $MODELS after download."
ok "Model at $GGUF"

# ---- 5. Write the local config ---------------------------------------------
# Sourced by serve-llm.sh (to launch the server) and viewer/serve_app.sh (to point the
# analysis UI at it). Reasoning is disabled: for this extractive summarisation workload
# it roughly halves run time at equal-or-better quality (see README).
cat > "$ROOT/analysis/.wa-env" <<EOF
# Written by setup.sh — local model configuration. Safe to edit.
export WA_LLM_GGUF="$GGUF"
export WA_BACKEND_URL="http://127.0.0.1:8083/v1"
export WA_ENABLE_THINKING="false"
export WA_NUM_CTX="32768"
EOF
printf '%s\n' "$(basename "$GGUF")" > "$ROOT/analysis/.model"
ok "Config written to analysis/.wa-env"

# ---- 6. The read-only bridge ------------------------------------------------
say "Read-only bridge"
if [[ -d "$BRIDGE_DIR/.git" ]]; then ok "bridge already cloned"
else git clone "$BRIDGE_REPO" "$BRIDGE_DIR" || die "git clone failed"; ok "cloned"; fi

# ---- 7. Link the device (human-only) ---------------------------------------
say "Link your WhatsApp"
if [[ -f "$LIVE_DB" ]] && [[ "$(sqlite3 "file:$LIVE_DB?mode=ro" 'SELECT COUNT(*) FROM messages' 2>/dev/null || echo 0)" -gt 0 ]]; then
  ok "Already linked and synced ($(sqlite3 "file:$LIVE_DB?mode=ro" 'SELECT COUNT(*) FROM messages') messages)."
else
  echo "   In a SEPARATE terminal window, run:"
  echo
  echo "       cd \"$BRIDGE_DIR/whatsapp-bridge\" && go run main.go"
  echo
  echo "   It prints a QR code. On your phone: WhatsApp > Settings > Linked Devices"
  echo "   > Link a Device > scan it. Then leave it running until you see"
  echo "   'History sync complete' (a few minutes on a large account)."
  echo
  read -rp "   Press Enter here once history sync has finished... " _
  [[ -f "$LIVE_DB" ]] || die "No data yet at $LIVE_DB — did the bridge run and sync?"
fi

# ---- 8. Build the snapshot --------------------------------------------------
say "Building the read-only snapshot"
"$ROOT/analysis/make_snapshot.sh" || die "Snapshot build failed."

# ---- 9. Done ----------------------------------------------------------------
say "Done"
echo "   The model runs as a local server you start when you want to analyse:"
echo
echo "       ./serve-llm.sh            # in its own terminal; serves on 127.0.0.1:8083"
echo
echo "   Then, in another terminal:"
echo "       ./viewer/serve_app.sh     # analysis UI  -> http://127.0.0.1:8002"
echo "       ./viewer/serve.sh         # raw browse   -> http://127.0.0.1:8001"
echo "       source analysis/.wa-env && .venv/bin/python analysis/synthesize.py --list"
echo
echo "   To refresh later: re-run the bridge to sync, then ./analysis/make_snapshot.sh"
