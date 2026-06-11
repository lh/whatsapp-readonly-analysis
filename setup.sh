#!/usr/bin/env bash
# Onboarding for WhatsApp read-only analysis.
# Safe to re-run: each step checks what's already done. Prompts before installing
# anything; never uses sudo without asking. The QR step is human-only by design.
set -uo pipefail

ROOT="$(cd "$(dirname "$0")" && pwd)"
BRIDGE_REPO="https://github.com/lh/whatsapp-mcp-readonly.git"
BRIDGE_DIR="$ROOT/ingest/whatsapp-mcp"
LIVE_DB="$BRIDGE_DIR/whatsapp-bridge/store/messages.db"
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

ollama_up() { ollama list >/dev/null 2>&1; }

start_ollama() {
  ollama_up && { ok "Ollama server up"; return 0; }
  warn "Ollama server not responding; starting it..."
  nohup ollama serve >/tmp/ollama-serve.log 2>&1 &
  for _ in $(seq 1 10); do sleep 1; ollama_up && { ok "Ollama server up"; return 0; }; done
  die "Could not start 'ollama serve'. Start it manually and re-run."
}

update_ollama() {  # returns 0 if an update was performed
  if [[ "$OS" == "Darwin" ]]; then
    if brew list ollama >/dev/null 2>&1; then
      ask "Update Ollama with 'brew upgrade ollama'?" && { brew upgrade ollama; return 0; }
    else
      warn "Your Ollama isn't Homebrew-managed (likely the Ollama.app)."
      echo "   Update it from https://ollama.com/download (or the app's updater), then re-run ./setup.sh."
    fi
    return 1
  fi
  ask "Update Ollama via the official install script?" && { curl -fsSL https://ollama.com/install.sh | sh; return 0; }
  return 1
}

pull_model() {  # $1 = tag. Detects 'too old' and offers to update + retry.
  local log=/tmp/wa-ollama-pull.log
  ollama pull "$1" 2>&1 | tee "$log"
  (( ${PIPESTATUS[0]} == 0 )) && return 0
  if grep -qiE "newer version|requires|412|too old" "$log"; then
    warn "This Ollama is too old to pull $1 (Gemma 4 needs a recent Ollama)."
    if update_ollama; then start_ollama; echo "   Retrying pull..."; ollama pull "$1"; return $?; fi
  fi
  return 1
}

say "WhatsApp read-only analysis — setup"
echo "   This is read-only: nothing here can send a WhatsApp message or leave your machine."
echo "   You'll link a companion device by scanning a QR, then analyse locally with Ollama."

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

# ---- 2. Ollama --------------------------------------------------------------
say "Ollama (local model runtime)"
if have ollama; then ok "ollama found ($(ollama --version 2>/dev/null | head -1))"
else
  if [[ "$OS" == "Darwin" ]]; then brew_install ollama ollama
  elif ask "Install Ollama via the official script (curl https://ollama.com/install.sh)?"; then
    curl -fsSL https://ollama.com/install.sh | sh || die "Ollama install failed"
  else die "Install Ollama from https://ollama.com then re-run."; fi
fi
start_ollama

# ---- 3. Pick + pull a model by RAM -----------------------------------------
say "Choosing a model for your hardware"
if [[ "$OS" == "Darwin" ]]; then RAM_GB=$(( $(sysctl -n hw.memsize) / 1024 / 1024 / 1024 ))
else RAM_GB=$(( $(awk '/MemTotal/{print $2}' /proc/meminfo) / 1024 / 1024 )); fi
echo "   Detected ~${RAM_GB} GB RAM."
if [[ -n "${WA_ANALYSIS_MODEL:-}" ]]; then MODEL="$WA_ANALYSIS_MODEL"; note="(from \$WA_ANALYSIS_MODEL)"
elif (( RAM_GB >= 32 )); then MODEL="gemma4:26b-a4b-it-qat"; note="(~16 GB download, best quality)"
elif (( RAM_GB >= 16 )); then MODEL="gemma4:12b-it-qat"; note="(~7 GB download, fits 16 GB)"
else MODEL="gemma4:12b-it-qat"; note="(~7 GB; tight on <16 GB — may be slow)"; fi
echo "   Recommended: $MODEL $note"
if ! ask "Use this model?"; then read -rp "   Enter an Ollama model tag to use instead: " MODEL; fi
if ollama list 2>/dev/null | grep -q "^${MODEL%% *}"; then ok "$MODEL already pulled"
else echo "   Pulling $MODEL (one-time, large)..."
  pull_model "$MODEL" || die "Could not pull $MODEL. Update Ollama (https://ollama.com/download) and re-run."
fi
printf '%s\n' "$MODEL" > "$ROOT/analysis/.model"
ok "Model recorded in analysis/.model"

# ---- 4. Python environment --------------------------------------------------
say "Python environment"
if [[ ! -x "$ROOT/.venv/bin/python" ]]; then python3 -m venv "$ROOT/.venv" || die "venv creation failed"; fi
"$ROOT/.venv/bin/python" -m pip install --quiet --upgrade pip
"$ROOT/.venv/bin/pip" install --quiet flask markdown datasette || die "pip install failed"
ok "flask, markdown, datasette installed in ./.venv"

# ---- 5. The read-only bridge ------------------------------------------------
say "Read-only bridge"
if [[ -d "$BRIDGE_DIR/.git" ]]; then ok "bridge already cloned"
else git clone "$BRIDGE_REPO" "$BRIDGE_DIR" || die "git clone failed"; ok "cloned"; fi

# ---- 6. Link the device (human-only) ---------------------------------------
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

# ---- 7. Build the snapshot --------------------------------------------------
say "Building the read-only snapshot"
"$ROOT/analysis/make_snapshot.sh" || die "Snapshot build failed."

# ---- 8. Done ----------------------------------------------------------------
say "Done"
echo "   Launch the analysis UI:   ./viewer/serve_app.sh   then open http://127.0.0.1:8002"
echo "   Raw browse / search:      ./viewer/serve.sh       then open http://127.0.0.1:8001"
echo "   CLI:                      .venv/bin/python analysis/synthesize.py --list"
echo
echo "   To refresh later: re-run the bridge to sync, then ./analysis/make_snapshot.sh"
