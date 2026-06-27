"""Persistent cache for analysis reports.

Keyed by (chat_jid, mode, since, until, model). Entries rotate out after TTL_DAYS
unless `saved`. This is derived data about the chats (sensitive) -> the cache/ dir
is gitignored. It is a normal writable store; it never touches the read-only snapshot.
Timestamps are stored in UTC.
"""
import datetime
import sqlite3
from pathlib import Path

CACHE_DB = Path(__file__).resolve().parent.parent / "cache" / "analyses.db"
TTL_DAYS = 10


def _conn():
    CACHE_DB.parent.mkdir(exist_ok=True)
    c = sqlite3.connect(CACHE_DB)
    c.row_factory = sqlite3.Row
    c.execute("""CREATE TABLE IF NOT EXISTS analyses(
        id INTEGER PRIMARY KEY,
        chat_jid TEXT, chat_name TEXT, mode TEXT,
        since TEXT, until TEXT, model TEXT,
        n_messages INTEGER, report TEXT,
        created_at TEXT, saved INTEGER DEFAULT 0,
        -- The key has no backend column: it assumes one backend per environment
        -- ($WA_BACKEND_URL set once). If you switch backends while keeping the same
        -- model string, clear the cache (or a report from the old backend is served
        -- labelled as the new one). Add a backend column only if the viewer ever
        -- selects backend per request.
        UNIQUE(chat_jid, mode, since, until, model))""")
    return c


def _now():
    return datetime.datetime.now(datetime.timezone.utc).isoformat()


def purge_expired():
    cutoff = (datetime.datetime.now(datetime.timezone.utc)
              - datetime.timedelta(days=TTL_DAYS)).isoformat()
    with _conn() as c:
        c.execute("DELETE FROM analyses WHERE saved=0 AND created_at < ?", (cutoff,))


def get(chat_jid, mode, since, until, model):
    with _conn() as c:
        return c.execute(
            "SELECT * FROM analyses WHERE chat_jid=? AND mode=? AND since=? AND until=? AND model=?",
            (chat_jid, mode, since or "", until or "", model)).fetchone()


def get_by_id(aid):
    with _conn() as c:
        return c.execute("SELECT * FROM analyses WHERE id=?", (aid,)).fetchone()


def list_for_chat(chat_jid):
    with _conn() as c:
        return c.execute(
            "SELECT * FROM analyses WHERE chat_jid=? ORDER BY saved DESC, created_at DESC",
            (chat_jid,)).fetchall()


def put(chat_jid, chat_name, mode, since, until, model, n_messages, report):
    with _conn() as c:
        c.execute("""INSERT INTO analyses
            (chat_jid,chat_name,mode,since,until,model,n_messages,report,created_at,saved)
            VALUES(?,?,?,?,?,?,?,?,?,0)
            ON CONFLICT(chat_jid,mode,since,until,model) DO UPDATE SET
              report=excluded.report, n_messages=excluded.n_messages,
              created_at=excluded.created_at, chat_name=excluded.chat_name""",
            (chat_jid, chat_name, mode, since or "", until or "", model, n_messages, report, _now()))
        return c.execute(
            "SELECT id FROM analyses WHERE chat_jid=? AND mode=? AND since=? AND until=? AND model=?",
            (chat_jid, mode, since or "", until or "", model)).fetchone()[0]


def set_saved(aid, saved):
    with _conn() as c:
        c.execute("UPDATE analyses SET saved=? WHERE id=?", (1 if saved else 0, aid))


def age_str(created_at):
    try:
        then = datetime.datetime.fromisoformat(created_at)
    except ValueError:
        return ""
    delta = datetime.datetime.now(datetime.timezone.utc) - then
    s = int(delta.total_seconds())
    if s < 3600:
        return f"{s // 60}m ago"
    if s < 86400:
        return f"{s // 3600}h ago"
    return f"{s // 86400}d ago"
