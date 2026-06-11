#!/usr/bin/env python3
"""Local, read-only analysis UI: pick a chat + mode, see a rendered Gemma report.

Reuses analysis/synthesize.py. Reads the snapshot mode=ro only. Binds loopback;
no write or send path. Fully offline (system fonts, no external resources).

Run:  ./viewer/serve_app.sh   (or: python3 viewer/app.py)
"""
import html
import sqlite3
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "analysis"))
import synthesize as S  # noqa: E402
import cache as C  # noqa: E402

try:
    from flask import Flask, request, redirect
    import markdown as md
except ImportError:
    sys.exit("Missing deps. Install with: pip install flask markdown")

app = Flask(__name__)


def ro_conn():
    return sqlite3.connect(f"file:{S.SNAPSHOT}?mode=ro", uri=True)


def chats():
    with ro_conn() as c:
        return c.execute(
            """SELECT c.jid, COALESCE(NULLIF(c.name,''), c.jid) AS name, COUNT(*) AS n
               FROM messages m JOIN chats c ON c.jid = m.chat_jid
               GROUP BY m.chat_jid ORDER BY n DESC""").fetchall()


def chat_name(jid):
    with ro_conn() as c:
        row = c.execute("SELECT COALESCE(NULLIF(name,''), jid) FROM chats WHERE jid=?",
                        (jid,)).fetchone()
    return row[0] if row else jid


LAYOUT = """<!doctype html><html><head><meta charset="utf-8">
<title>WhatsApp analysis</title>
<style>
 :root {{ --bg:#0f1419; --panel:#1a212b; --line:#2b3542; --fg:#e6edf3; --mut:#8b98a8; --acc:#4493f8; }}
 * {{ box-sizing:border-box; }}
 body {{ margin:0; font:15px/1.55 -apple-system,BlinkMacSystemFont,"Segoe UI",Helvetica,Arial,sans-serif;
        background:var(--bg); color:var(--fg); display:flex; height:100vh; overflow:hidden; }}
 aside {{ width:300px; border-right:1px solid var(--line); display:flex; flex-direction:column; }}
 aside h1 {{ font-size:14px; text-transform:uppercase; letter-spacing:.06em; color:var(--mut);
            margin:0; padding:16px; border-bottom:1px solid var(--line); }}
 #filter {{ margin:10px; padding:8px 10px; background:var(--panel); border:1px solid var(--line);
            border-radius:8px; color:var(--fg); }}
 .chats {{ overflow-y:auto; flex:1; }}
 .chat {{ display:flex; justify-content:space-between; gap:8px; padding:9px 16px; text-decoration:none;
          color:var(--fg); border-bottom:1px solid var(--line); }}
 .chat:hover {{ background:var(--panel); }}
 .chat.sel {{ background:#172234; border-left:3px solid var(--acc); }}
 .chat .n {{ color:var(--mut); font-variant-numeric:tabular-nums; }}
 main {{ flex:1; overflow-y:auto; padding:28px 36px; }}
 .controls {{ display:flex; gap:12px; align-items:flex-end; flex-wrap:wrap; margin-bottom:20px;
              padding-bottom:20px; border-bottom:1px solid var(--line); }}
 label {{ display:block; font-size:12px; color:var(--mut); margin-bottom:4px; }}
 select,input[type=date] {{ background:var(--panel); border:1px solid var(--line); color:var(--fg);
                            padding:8px 10px; border-radius:8px; }}
 button {{ background:var(--acc); color:#fff; border:0; padding:9px 18px; border-radius:8px;
           font-weight:600; cursor:pointer; }}
 .report h2 {{ border-bottom:1px solid var(--line); padding-bottom:6px; margin-top:28px; }}
 .report blockquote {{ border-left:3px solid var(--acc); margin:10px 0; padding:4px 14px;
                       color:var(--mut); background:var(--panel); border-radius:0 8px 8px 0; }}
 .report code {{ background:var(--panel); padding:2px 5px; border-radius:4px; }}
 .muted {{ color:var(--mut); }}
 .err {{ background:#2d1618; border:1px solid #5c2326; padding:12px 16px; border-radius:8px; }}
 #overlay {{ display:none; position:fixed; inset:0; background:rgba(15,20,25,.85);
             align-items:center; justify-content:center; flex-direction:column; gap:18px; }}
 .spin {{ width:38px; height:38px; border:4px solid var(--line); border-top-color:var(--acc);
          border-radius:50%; animation:spin 1s linear infinite; }}
 @keyframes spin {{ to {{ transform:rotate(360deg); }} }}
 .metabar {{ display:flex; align-items:center; gap:10px; margin:16px 0 6px; padding:8px 12px;
             background:var(--panel); border:1px solid var(--line); border-radius:8px; }}
 .metabar .spacer {{ flex:1; }}
 .tag {{ background:#172234; color:var(--acc); padding:2px 9px; border-radius:20px; font-size:12px;
         font-weight:600; text-transform:uppercase; letter-spacing:.04em; }}
 .ghost {{ background:transparent; border:1px solid var(--line); color:var(--fg); padding:6px 12px;
           font-weight:500; }}
 .section-h {{ font-size:12px; text-transform:uppercase; letter-spacing:.06em; color:var(--mut);
               margin:22px 0 6px; }}
 .crow {{ display:flex; align-items:center; gap:10px; padding:6px 0; border-bottom:1px solid var(--line); }}
 .crow a {{ color:var(--acc); text-decoration:none; font-weight:600; text-transform:capitalize; }}
 .star {{ background:none; border:0; color:#e3b341; font-size:16px; cursor:pointer; padding:0 2px; }}
 form.inline {{ display:inline; }}
</style></head><body>
<aside>
  <h1>Chats</h1>
  <input id="filter" placeholder="filter chats..." oninput="filterChats()">
  <div class="chats">{chat_list}</div>
</aside>
<main>{main}</main>
<div id="overlay"><div class="spin"></div><div>Analysing the full history with Gemma...<br>
  <span class="muted">map-reduce over the whole chat - this can take a few minutes</span></div></div>
<script>
 function filterChats() {{ var q=document.getElementById('filter').value.toLowerCase();
   document.querySelectorAll('.chat').forEach(function(e){{
     e.style.display = e.dataset.name.indexOf(q)>=0 ? '' : 'none'; }}); }}
 function showOverlay() {{ document.getElementById('overlay').style.display='flex'; }}
 document.querySelectorAll('form.runs').forEach(function(f){{ f.addEventListener('submit', showOverlay); }});
</script>
</body></html>"""


def _result_panel(res):
    if not res["id"]:                       # error / no-data: just show the message
        return f'<div class="report">{res["html"]}</div>'
    star = "★ Saved" if res["saved"] else "☆ Save"
    freshness = f"cached · {res['age']}" if res["cached"] else "just now"
    return f"""<div class="metabar">
      <span class="tag">{html.escape(res['mode'])}</span>
      <span class="muted">{html.escape(res['window'])} · {res['n']} msgs · {freshness}</span>
      <span class="spacer"></span>
      <form class="inline" method="post" action="/save">
        <input type="hidden" name="id" value="{res['id']}">
        <input type="hidden" name="back" value="{html.escape(res['chat_jid'])}">
        <button class="ghost">{star}</button>
      </form>
      <form class="inline runs" method="post" action="/analyze">
        <input type="hidden" name="jid" value="{html.escape(res['chat_jid'])}">
        <input type="hidden" name="mode" value="{html.escape(res['mode'])}">
        <input type="hidden" name="since" value="{html.escape(res['since'])}">
        <input type="hidden" name="until" value="{html.escape(res['until'])}">
        <input type="hidden" name="fresh" value="1">
        <button class="ghost">Re-run fresh</button>
      </form>
    </div>
    <div class="report">{res['html']}</div>"""


def _cached_list(jid):
    rows = C.list_for_chat(jid)
    if not rows:
        return '<p class="muted">No saved or recent analyses yet for this chat.</p>'
    out = []
    for r in rows:
        star = "★" if r["saved"] else "☆"
        rng = f'{r["since"] or "start"}..{r["until"] or "end"}'
        out.append(f"""<div class="crow">
          <form class="inline" method="post" action="/save">
            <input type="hidden" name="id" value="{r['id']}">
            <input type="hidden" name="back" value="{html.escape(jid)}">
            <button class="star" title="save / unsave">{star}</button>
          </form>
          <a href="/?jid={html.escape(jid)}&amp;view={r['id']}">{html.escape(r['mode'])}</a>
          <span class="muted">{html.escape(rng)}</span>
          <span class="spacer"></span>
          <span class="muted">{C.age_str(r['created_at'])}</span>
        </div>""")
    return "".join(out)


def _result_from_row(r, cached=True):
    return {
        "id": r["id"], "chat_jid": r["chat_jid"], "mode": r["mode"],
        "since": r["since"], "until": r["until"],
        "window": f'{r["since"] or "start"} .. {r["until"] or "end"}',
        "n": r["n_messages"], "age": C.age_str(r["created_at"]), "saved": r["saved"],
        "cached": cached, "html": md.markdown(r["report"], extensions=["extra", "sane_lists"]),
    }


def _error_result(jid, mode, since, until, html_msg, window="", n=0):
    return {"id": 0, "chat_jid": jid, "mode": mode, "since": since or "", "until": until or "",
            "window": window, "n": n, "age": "", "saved": 0, "cached": False, "html": html_msg}


def render(selected=None, result=None, vals=None):
    vals = vals or {}
    rows = chats()
    items = "".join(
        f'<a class="chat {"sel" if jid==selected else ""}" data-name="{html.escape(name.lower())}" '
        f'href="/?jid={html.escape(jid)}"><span>{html.escape(name)}</span>'
        f'<span class="n">{n}</span></a>'
        for jid, name, n in rows)

    if not selected:
        main = ('<h2>Pick a chat</h2><p class="muted">Choose a chat on the left, then run a '
                'thematic analysis, timeline, brief, or extraction over its full history. '
                'Results are cached and listed per chat; star one to keep it past the 10-day '
                'rotation. Raw browsing/search lives in Datasette '
                '(<code>./viewer/serve.sh</code>).</p>')
    else:
        name = chat_name(selected)
        modes = "".join(
            f'<option value="{m}" {"selected" if vals.get("mode")==m else ""}>{m}</option>'
            for m in S.PROMPTS)
        panel = _result_panel(result) if result else (
            '<p class="muted">Pick a mode and date range, then Analyse - or open a '
            'saved/recent one below.</p>')
        main = f"""<h2>{html.escape(name)}</h2>
        <form class="runs" method="post" action="/analyze">
          <input type="hidden" name="jid" value="{html.escape(selected)}">
          <div class="controls">
            <div><label>Analysis</label><select name="mode">{modes}</select></div>
            <div><label>From</label><input type="date" name="since" value="{vals.get('since','')}"></div>
            <div><label>To</label><input type="date" name="until" value="{vals.get('until','')}"></div>
            <button type="submit">Analyse</button>
          </div>
        </form>
        {panel}
        <div class="section-h">Saved &amp; recent for this chat</div>
        {_cached_list(selected)}"""
    return LAYOUT.format(chat_list=items, main=main)


@app.get("/")
def index():
    C.purge_expired()
    view = request.args.get("view")
    if view:
        r = C.get_by_id(view)
        if r:
            return render(r["chat_jid"], _result_from_row(r),
                          {"mode": r["mode"], "since": r["since"], "until": r["until"]})
    return render(selected=request.args.get("jid"))


@app.post("/analyze")
def analyze():
    C.purge_expired()
    jid = request.form["jid"]
    mode = request.form.get("mode", "themes")
    since = request.form.get("since") or None
    until = request.form.get("until") or None
    fresh = request.form.get("fresh") == "1"
    vals = {"mode": mode, "since": since or "", "until": until or ""}

    if not fresh:
        hit = C.get(jid, mode, since, until, S.DEFAULT_MODEL)
        if hit:
            return render(jid, _result_from_row(hit), vals)

    with ro_conn() as c:
        rows, _ = S.fetch_slice(c, jid, since, until, 0)
    if not rows:
        return render(jid, _error_result(jid, mode, since, until,
                      '<div class="err">No text messages in that range.</div>'), vals)
    name = chat_name(jid)
    window = f"{since or 'start'} .. {until or 'end'}"
    try:
        report = S.run_analysis(S.DEFAULT_MODEL, mode, name, window, rows, 0.2)
    except RuntimeError as e:
        return render(jid, _error_result(jid, mode, since, until,
                      f'<div class="err">{html.escape(str(e))}</div>', window, len(rows)), vals)
    aid = C.put(jid, name, mode, since, until, S.DEFAULT_MODEL, len(rows), report)
    return render(jid, _result_from_row(C.get_by_id(aid), cached=False), vals)


@app.post("/save")
def save():
    aid = request.form["id"]
    back = request.form["back"]
    r = C.get_by_id(aid)
    if r:
        C.set_saved(aid, not r["saved"])
    return redirect(f"/?jid={back}&view={aid}")


if __name__ == "__main__":
    if not S.SNAPSHOT.exists():
        sys.exit("Snapshot missing. Run analysis/make_snapshot.sh first.")
    app.run(host="127.0.0.1", port=8002, threaded=True)
