#!/usr/bin/env python3
"""Summarise a slice of WhatsApp history with a local LLM (default Gemma 4 via Ollama).

Deterministic SQL does the slicing and counting; the model only synthesises.
Reads the read-only snapshot exclusively. Talks to a local OpenAI-compatible server
on localhost only ($WA_BACKEND_URL; Ollama, llama.cpp, or MLX). No other network.

Examples:
  # list the biggest chats so you can pick one
  python3 analysis/synthesize.py --list

  # extract from a named chat, optionally bounded by date
  python3 analysis/synthesize.py --chat "Book Club" --since 2026-01-01
"""
import argparse
import json
import os
import sqlite3
import sys
import urllib.error
import urllib.request
from pathlib import Path

SNAPSHOT = Path(__file__).resolve().parent.parent / "snapshot" / "messages_snapshot.db"

# Backend: any local OpenAI-compatible server (/v1/chat/completions). Ollama, llama.cpp's
# llama-server, and MLX's mlx_lm.server all qualify. Default targets Ollama's /v1 endpoint
# so the incumbent stays the zero-config rollback; override with $WA_BACKEND_URL.
DEFAULT_BACKEND_URL = "http://localhost:11434/v1"
BACKEND_URL = os.environ.get("WA_BACKEND_URL", DEFAULT_BACKEND_URL).rstrip("/")

# Bench-only seam: when set, call_chat prepends this to the system prompt so each run
# has a unique prefix that defeats server-side prompt/KV caching (otherwise repeated
# identical benchmark runs report cached, non-representative prefill). Empty = no-op
# in production.
PROMPT_NONCE = ""


def _default_model():
    """Resolve the model: $WA_ANALYSIS_MODEL, else analysis/.model, else the 26B QAT.
    setup.sh writes .model based on available RAM."""
    env = os.environ.get("WA_ANALYSIS_MODEL")
    if env:
        return env.strip()
    f = Path(__file__).resolve().parent / ".model"
    if f.exists() and f.read_text().strip():
        return f.read_text().strip()
    return "gemma4:26b-a4b-it-qat"


DEFAULT_MODEL = _default_model()
# Single source of truth for context: drives both the client-side chunking budget
# (transcript_budget_chars) and the startup context probe. On /v1 the server's real
# context is set at launch (llama.cpp -c, Ollama OLLAMA_CONTEXT_LENGTH), so this value
# and the serve-layer setting MUST agree or transcripts silently truncate.
NUM_CTX = int(os.environ.get("WA_NUM_CTX", "32768"))   # fits 48GB
OUTPUT_RESERVE = 2500    # tokens left for the model's reply

# Optional output cap. Unset (0) => the request omits max_tokens, so Ollama/llama.cpp
# generate until EOS (reports may run long). REQUIRED for MLX: mlx_lm.server defaults to
# a tiny max_tokens and otherwise truncates every reply (often entirely inside its
# reasoning block, yielding empty content). Set generously so real reports finish on
# `stop`, not `length`.
MAX_TOKENS = int(os.environ.get("WA_MAX_TOKENS", "0"))

# Reasoning control. Unset => send nothing (backend default; current behaviour). When set,
# pass chat_template_kwargs.enable_thinking to the server. Disabling reasoning on the
# extractive map step is ~2-4x cheaper at equal specificity and sidesteps the Gemma-4 MLX
# runaway-reasoning bug (ml-explore/mlx-lm#1352, empty content / finish_reason=length).
# Honoured by mlx_lm.server and llama-server; verify per backend (Ollama may differ).
_thinking = os.environ.get("WA_ENABLE_THINKING")
ENABLE_THINKING = None if _thinking is None else _thinking.strip().lower() in ("1", "true", "yes", "on")

OVERHEAD = 800           # system prompt + framing
CHARS_PER_TOKEN = 2.5    # WhatsApp transcripts measured ~2.7 chars/token (LIDs, phone
                         # numbers, timestamps tokenize densely). 2.5 keeps map-reduce
                         # chunks under context; =4 silently overflowed it.

_BASE = ("You are an analyst reading a slice of a WhatsApp group chat. Use ONLY what is "
         "actually in the transcript; never invent. Be faithful and concrete, cite "
         "approximate dates, and name participants where the transcript does.\n\n")

PROMPTS = {
    "extract": _BASE + """Produce these sections as markdown, omitting any with no content:

## Decisions made
## Commitments (who committed to what)
## Action points (open tasks, and owners if stated)
## Disputes / disagreements
## Open questions (raised but not resolved)

Leave out a section rather than padding it.""",

    "themes": _BASE + """Write a thematic analysis as markdown:

## Overview
One short paragraph: what this chat is fundamentally about.

## Major themes
For each recurring theme (aim for 4-8): a bold title, what it covers, how it
evolved over the period, the main tension or disagreement within it, and who
tends to drive it. Quote a short representative line where it sharpens the point.

## Cross-cutting tensions
Conflicts or fault lines that run across multiple themes.

## What's unresolved
Threads still open at the end of the slice.""",

    "timeline": _BASE + """Produce a chronological narrative of the key developments as markdown.
Group by date or period (## headings). Under each, bullet the turning points,
decisions, and notable exchanges - what changed and why it mattered. Focus on
the through-line of events, not a message-by-message recap.""",

    "brief": _BASE + """Write a tight executive brief for someone who has not followed this chat:

## What this is
## Current state
## What needs attention now

Three short sections, no padding. Lead with what matters most.""",
}


def connect_ro(path: Path) -> sqlite3.Connection:
    if not path.exists():
        sys.exit(f"ERROR: snapshot not found at {path}. Run analysis/make_snapshot.sh first.")
    return sqlite3.connect(f"file:{path}?mode=ro", uri=True)


def list_chats(conn: sqlite3.Connection, limit: int = 25) -> None:
    rows = conn.execute(
        """SELECT c.name, c.jid, COUNT(*) AS msgs
           FROM messages m JOIN chats c ON c.jid = m.chat_jid
           GROUP BY m.chat_jid ORDER BY msgs DESC LIMIT ?""",
        (limit,),
    ).fetchall()
    print(f"{'messages':>8}  {'name':40}  jid")
    for name, jid, msgs in rows:
        print(f"{msgs:>8}  {(name or '(no name)')[:40]:40}  {jid}")


def resolve_chat(conn: sqlite3.Connection, chat: str) -> tuple[str, str]:
    """Return (jid, name). Accepts a JID directly, or a case-insensitive name substring."""
    if "@" in chat:
        row = conn.execute("SELECT jid, name FROM chats WHERE jid = ?", (chat,)).fetchone()
        if not row:
            sys.exit(f"ERROR: no chat with jid {chat}")
        return row[0], row[1] or chat

    matches = conn.execute(
        "SELECT jid, name FROM chats WHERE name LIKE ? COLLATE NOCASE ORDER BY name",
        (f"%{chat}%",),
    ).fetchall()
    if not matches:
        sys.exit(f"ERROR: no chat name matching '{chat}'. Try --list.")
    if len(matches) > 1:
        print(f"'{chat}' is ambiguous; matches:", file=sys.stderr)
        for jid, name in matches:
            print(f"  {name}  ({jid})", file=sys.stderr)
        sys.exit("Narrow the --chat term or pass a JID.")
    return matches[0][0], matches[0][1] or chat


def fetch_slice(conn, jid, since, until, max_messages):
    sql = ["SELECT timestamp, sender, is_from_me, content FROM messages",
           "WHERE chat_jid = ? AND content IS NOT NULL AND content != ''"]
    params = [jid]
    if since:
        sql.append("AND substr(timestamp,1,10) >= ?"); params.append(since)
    if until:
        sql.append("AND substr(timestamp,1,10) <= ?"); params.append(until)
    sql.append("ORDER BY timestamp ASC")
    rows = conn.execute(" ".join(sql), params).fetchall()
    truncated = False
    if max_messages and len(rows) > max_messages:
        truncated = True
        rows = rows[-max_messages:]  # keep the most recent within the window
    return rows, truncated


MAP_PROMPT = _BASE + """This is one part of a longer chat, given in chronological order.
Produce TERSE notes in CHRONOLOGICAL ORDER, grouped under bold date or date-range
headings (e.g. **2026-04-16 to 2026-04-17**). Under each heading, bullet the key
themes/topics, decisions, commitments, disputes, notable events, and open questions
from that period. Every note must stay attached to its date heading; do not regroup
by theme. No intro or conclusion - just the dated notes. They will be combined with
notes from other parts for a final analysis."""


def format_line(row) -> str:
    timestamp, sender, is_from_me, content = row
    who = "me" if is_from_me else f"+{sender}"
    return f"[{timestamp[:16]}] {who}: {content}"


def format_transcript(rows) -> str:
    return "\n".join(format_line(r) for r in rows)


def transcript_budget_chars() -> int:
    return int((NUM_CTX - OUTPUT_RESERVE - OVERHEAD) * CHARS_PER_TOKEN)


def chunk_rows(rows, budget_chars):
    """Split rows into chronological chunks whose transcript fits the budget."""
    chunks, cur, size = [], [], 0
    for r in rows:
        ln = len(format_line(r)) + 1
        if cur and size + ln > budget_chars:
            chunks.append(cur); cur, size = [], 0
        cur.append(r); size += ln
    if cur:
        chunks.append(cur)
    return chunks


_probed_urls: set[str] = set()


def _probe_context(base_url: str) -> None:
    """Verify the server's real context window is at least NUM_CTX, once per URL.

    llama.cpp's llama-server exposes /props with n_ctx; if it reports less than the
    client's chunking budget we fail loud rather than truncate transcripts silently
    (the bug that bit twice before num_ctx was forced). Backends without /props (Ollama
    /v1, MLX) can't be read this way, so they degrade to a warning: their context must
    be guaranteed at launch (OLLAMA_CONTEXT_LENGTH / model config)."""
    if base_url in _probed_urls:
        return
    _probed_urls.add(base_url)
    root = base_url[:-3] if base_url.endswith("/v1") else base_url
    props_url = root.rstrip("/") + "/props"
    try:
        with urllib.request.urlopen(props_url, timeout=5) as resp:
            props = json.load(resp)
    except (urllib.error.URLError, ValueError):
        print(f"note: backend at {base_url} exposes no /props; cannot verify its context "
              f"matches WA_NUM_CTX={NUM_CTX}. Ensure it was started with at least that "
              f"context (Ollama: OLLAMA_CONTEXT_LENGTH={NUM_CTX}).", file=sys.stderr)
        return
    n_ctx = (props.get("default_generation_settings") or {}).get("n_ctx") or props.get("n_ctx")
    if n_ctx and n_ctx < NUM_CTX:
        raise RuntimeError(
            f"server context {n_ctx} < client budget WA_NUM_CTX={NUM_CTX}; transcripts "
            f"will be truncated. Restart the server with context >= {NUM_CTX} "
            f"(llama.cpp: -c {NUM_CTX}), or set WA_NUM_CTX={n_ctx} to match.")


def call_chat(model: str, system: str, user: str, temperature: float) -> str:
    """Synthesise one completion via a local OpenAI-compatible /v1 endpoint.

    Context is a serve-layer concern on /v1 (see NUM_CTX / _probe_context); it is not
    sent per-request. max_tokens is omitted by default (reports may legitimately run
    long); set $WA_MAX_TOKENS to cap output (required for MLX, see MAX_TOKENS)."""
    _probe_context(BACKEND_URL)
    if PROMPT_NONCE:
        system = f"{PROMPT_NONCE}\n{system}"
    url = f"{BACKEND_URL}/chat/completions"
    payload = {
        "model": model,
        "messages": [{"role": "system", "content": system},
                     {"role": "user", "content": user}],
        "stream": False,
        "temperature": temperature,
    }
    if MAX_TOKENS:
        payload["max_tokens"] = MAX_TOKENS
    if ENABLE_THINKING is not None:
        # Reasoning control is backend-dialect-specific: mlx_lm/llama-server read the jinja
        # chat_template_kwargs.enable_thinking; Ollama ignores that and reads the OpenAI
        # reasoning_effort. Send both when disabling - each backend honours the one it
        # understands and ignores the other (both mean "off", so no conflict).
        payload["chat_template_kwargs"] = {"enable_thinking": ENABLE_THINKING}
        if not ENABLE_THINKING:
            payload["reasoning_effort"] = "none"
    body = json.dumps(payload).encode()
    req = urllib.request.Request(url, data=body,
                                 headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=900) as resp:
            data = json.load(resp)
    except urllib.error.URLError as e:
        raise RuntimeError(f"could not reach a local OpenAI-compatible server at {url} "
                           f"({e.reason}). Is the backend running and the model loaded? "
                           f"(default: `ollama serve`; override with $WA_BACKEND_URL)")
    try:
        return data["choices"][0]["message"]["content"]
    except (KeyError, TypeError, IndexError):
        raise RuntimeError(f"unexpected response from {url}: {json.dumps(data)[:500]}")


def run_analysis(model, mode, name, window, rows, temperature):
    """Single call if the slice fits the context; otherwise map-reduce over chunks."""
    budget = transcript_budget_chars()
    transcript = format_transcript(rows)

    if len(transcript) <= budget:
        user = f"Chat: {name}\nWindow: {window}\nMessages: {len(rows)}\n\nTranscript:\n{transcript}"
        return call_chat(model, PROMPTS[mode], user, temperature)

    # Map: summarise each chunk into dated notes.
    chunks = chunk_rows(rows, budget)
    print(f"Slice exceeds context; map-reduce over {len(chunks)} chunks.", file=sys.stderr)
    notes = []
    for i, ch in enumerate(chunks, 1):
        print(f"  mapping chunk {i}/{len(chunks)} ({len(ch)} msgs) ...", file=sys.stderr)
        u = f"Chat: {name}\nPart {i} of {len(chunks)}\n\nTranscript:\n{format_transcript(ch)}"
        notes.append(f"--- Notes from part {i} ({ch[0][0][:10]} .. {ch[-1][0][:10]}) ---\n"
                     + call_chat(model, MAP_PROMPT, u, temperature))

    # Reduce: synthesise the requested report from the combined notes.
    print("  reducing notes into final report ...", file=sys.stderr)
    combined = "\n\n".join(notes)
    u = (f"Chat: {name}\nWindow: {window}\nThese are chronological notes distilled from "
         f"the full chat ({len(chunks)} parts). Base your analysis ONLY on them:\n\n{combined}")
    return call_chat(model, PROMPTS[mode], u, temperature)


def main() -> None:
    ap = argparse.ArgumentParser(description="Summarise a WhatsApp chat slice with a local LLM.")
    ap.add_argument("--chat", help="chat name substring or JID")
    ap.add_argument("--since", help="inclusive start date YYYY-MM-DD")
    ap.add_argument("--until", help="inclusive end date YYYY-MM-DD")
    ap.add_argument("--max-messages", type=int, default=0,
                    help="optional cap on messages (0 = no cap; map-reduce handles large slices)")
    ap.add_argument("--mode", choices=list(PROMPTS), default="extract",
                    help="analysis type: extract | themes | timeline | brief")
    ap.add_argument("--model", default=DEFAULT_MODEL)
    ap.add_argument("--temperature", type=float, default=0.2)
    ap.add_argument("--list", action="store_true", help="list the biggest chats and exit")
    args = ap.parse_args()

    conn = connect_ro(SNAPSHOT)

    if args.list:
        list_chats(conn)
        return
    if not args.chat:
        sys.exit("ERROR: --chat is required (or use --list).")

    jid, name = resolve_chat(conn, args.chat)
    rows, truncated = fetch_slice(conn, jid, args.since, args.until, args.max_messages)
    if not rows:
        sys.exit(f"No text messages in '{name}' for the given range.")

    window = f"{args.since or 'start'} .. {args.until or 'end'}"
    approx_tokens = int(len(format_transcript(rows)) / CHARS_PER_TOKEN)
    print(f"Chat: {name} ({jid})", file=sys.stderr)
    print(f"Slice: {len(rows)} messages, {window}, ~{approx_tokens:,} tokens"
          + (" [capped by --max-messages]" if truncated else ""), file=sys.stderr)
    print(f"Mode: {args.mode}. Synthesising with {args.model} via {BACKEND_URL} "
          f"(num_ctx={NUM_CTX}) ...\n", file=sys.stderr)
    try:
        print(run_analysis(args.model, args.mode, name, window, rows, args.temperature))
    except RuntimeError as e:
        sys.exit(f"ERROR: {e}")


if __name__ == "__main__":
    main()
