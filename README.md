# WhatsApp read-only analysis

Analyse your WhatsApp group chats with a **local** LLM, on your own machine, with a
guarantee that the system **physically cannot send a message or phone home**.

Most "WhatsApp + AI" tools are bots that send, or summarisers that ship your data to
a cloud model or a push service. This one is the opposite: the only network-capable
component is a bridge whose send code has been **removed at the source**, and all
analysis runs offline against a read-only snapshot using a local model (Ollama /
Gemma). Nothing leaves the machine.

## Why it's different

- **Read-only by construction.** The companion-device bridge is a fork of
  [whatsapp-mcp](https://github.com/lharries/whatsapp-mcp) with the send paths
  stripped out — see [whatsapp-mcp-readonly](https://github.com/lh/whatsapp-mcp-readonly).
  `/api/send` does not exist in the compiled binary.
- **Fully local, zero egress.** Analysis uses a local model via Ollama. The analysis
  plane has no outbound network; it works with wifi off.
- **Air-gapped snapshot.** Analysis never touches the live database. A consistent,
  read-only snapshot (`VACUUM INTO` + `chmod 0444`) is the boundary.
- **Deep, full-history analysis.** Deterministic SQL slices the data; the model only
  synthesises. Large chats are handled by map-reduce, so a thematic pass covers the
  whole history, not just the most recent context window.

The lethal-trifecta exposure that worries people about chat-reading agents (private
data + untrusted content + exfiltration) has no exfiltration leg here: there is no
send tool and no outbound network.

## Quick start

```bash
git clone https://github.com/lh/whatsapp-readonly-analysis.git
cd whatsapp-readonly-analysis
./setup.sh
```

`setup.sh` walks you through it: checks prerequisites, installs/starts Ollama, picks
and pulls a Gemma model that fits your RAM, clones the read-only bridge, links your
account (you scan a QR), builds the snapshot, and tells you how to launch the UI.

## What you get

- **Analysis UI** (`./viewer/serve_app.sh` → http://127.0.0.1:8002): pick a chat, a
  date range, and a mode — **themes / timeline / brief / extract** — and read the
  rendered report. Results are cached and listed per chat; star one to keep it past
  the 10-day rotation.
- **CLI** (`analysis/synthesize.py`):
  ```bash
  python3 analysis/synthesize.py --list
  python3 analysis/synthesize.py --chat "Book Club" --mode themes
  python3 analysis/synthesize.py --chat "Project Phoenix" --mode timeline --since 2026-01-01
  ```
- **Raw browse/search** (`./viewer/serve.sh` → http://127.0.0.1:8001): Datasette over
  the snapshot, read-only, with full-text search.

## Architecture

Two planes with a one-way file copy between them — the copy is the air gap.

```
ingest/   read-only bridge fork (whatsmeow). Network + credentials live here only.
snapshot/ immutable read-only snapshot + FTS index (regenerable).
analysis/ snapshot generation + local-LLM synthesis.
viewer/   read-only UIs (analysis + Datasette). No write or send path.
```

Refreshing the dataset means re-running the bridge, then re-running
`analysis/make_snapshot.sh` — never the reverse.

## Requirements

- macOS (Apple Silicon recommended) or Linux
- Go (to build the bridge), Python 3.11+, SQLite, [Ollama](https://ollama.com)
- Enough RAM for a local model: 32GB+ for the 26B, 16GB for the 12B (setup picks one)
- Python deps (installed by `setup.sh` into a local `.venv`): `flask`, `markdown`,
  `datasette`

## A note on privacy

This reads other people's messages. Keep it on an encrypted disk, keep the servers on
loopback (the default), and do not expose them to the internet. If you want to reach
the UI from your own devices, use a private overlay like Tailscale (`tailscale serve`),
never a public tunnel.

## Credit

Built on [whatsmeow](https://github.com/tulir/whatsmeow) and a read-only fork of
[lharries/whatsapp-mcp](https://github.com/lharries/whatsapp-mcp). MIT licensed.
