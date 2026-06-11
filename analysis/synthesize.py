#!/usr/bin/env python3
"""Summarise a slice of WhatsApp history with a local LLM (Ollama / Gemma 4).

Deterministic SQL does the slicing and counting; the model only synthesises.
Reads the read-only snapshot exclusively. No network except localhost Ollama.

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
OLLAMA_URL = "http://localhost:11434/api/chat"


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
NUM_CTX = 32768          # context window we ask Ollama to allocate (fits 48GB)
OUTPUT_RESERVE = 2500    # tokens left for the model's reply
OVERHEAD = 800           # system prompt + framing
CHARS_PER_TOKEN = 4      # rough estimate for budgeting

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
Produce TERSE notes that preserve dates: key themes/topics, decisions, commitments,
disputes, notable events, and open questions in this part. No intro or conclusion -
just the notes. They will be combined with notes from other parts for a final analysis."""


def format_line(row) -> str:
    timestamp, sender, is_from_me, content = row
    who = "me" if is_from_me else f"+{sender}"
    return f"[{timestamp[:16]}] {who}: {content}"


def format_transcript(rows) -> str:
    return "\n".join(format_line(r) for r in rows)


def transcript_budget_chars() -> int:
    return (NUM_CTX - OUTPUT_RESERVE - OVERHEAD) * CHARS_PER_TOKEN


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


def call_ollama(model: str, system: str, user: str, temperature: float) -> str:
    body = json.dumps({
        "model": model,
        "messages": [{"role": "system", "content": system},
                     {"role": "user", "content": user}],
        "stream": False,
        "options": {"num_ctx": NUM_CTX, "temperature": temperature},
    }).encode()
    req = urllib.request.Request(OLLAMA_URL, data=body,
                                 headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=900) as resp:
            data = json.load(resp)
    except urllib.error.URLError as e:
        raise RuntimeError(f"could not reach Ollama at {OLLAMA_URL} ({e.reason}). "
                           f"Is `ollama serve` running and the model pulled?")
    try:
        return data["message"]["content"]
    except (KeyError, TypeError):
        raise RuntimeError(f"unexpected Ollama response: {json.dumps(data)[:500]}")


def run_analysis(model, mode, name, window, rows, temperature):
    """Single call if the slice fits the context; otherwise map-reduce over chunks."""
    budget = transcript_budget_chars()
    transcript = format_transcript(rows)

    if len(transcript) <= budget:
        user = f"Chat: {name}\nWindow: {window}\nMessages: {len(rows)}\n\nTranscript:\n{transcript}"
        return call_ollama(model, PROMPTS[mode], user, temperature)

    # Map: summarise each chunk into dated notes.
    chunks = chunk_rows(rows, budget)
    print(f"Slice exceeds context; map-reduce over {len(chunks)} chunks.", file=sys.stderr)
    notes = []
    for i, ch in enumerate(chunks, 1):
        print(f"  mapping chunk {i}/{len(chunks)} ({len(ch)} msgs) ...", file=sys.stderr)
        u = f"Chat: {name}\nPart {i} of {len(chunks)}\n\nTranscript:\n{format_transcript(ch)}"
        notes.append(f"--- Notes from part {i} ({ch[0][0][:10]} .. {ch[-1][0][:10]}) ---\n"
                     + call_ollama(model, MAP_PROMPT, u, temperature))

    # Reduce: synthesise the requested report from the combined notes.
    print("  reducing notes into final report ...", file=sys.stderr)
    combined = "\n\n".join(notes)
    u = (f"Chat: {name}\nWindow: {window}\nThese are chronological notes distilled from "
         f"the full chat ({len(chunks)} parts). Base your analysis ONLY on them:\n\n{combined}")
    return call_ollama(model, PROMPTS[mode], u, temperature)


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
    approx_tokens = len(format_transcript(rows)) // CHARS_PER_TOKEN
    print(f"Chat: {name} ({jid})", file=sys.stderr)
    print(f"Slice: {len(rows)} messages, {window}, ~{approx_tokens:,} tokens"
          + (" [capped by --max-messages]" if truncated else ""), file=sys.stderr)
    print(f"Mode: {args.mode}. Synthesising with {args.model} (num_ctx={NUM_CTX}) ...\n",
          file=sys.stderr)
    try:
        print(run_analysis(args.model, args.mode, name, window, rows, args.temperature))
    except RuntimeError as e:
        sys.exit(f"ERROR: {e}")


if __name__ == "__main__":
    main()
