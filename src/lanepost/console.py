#!/usr/bin/env python3
"""console: one screen of every lane, what waits on you first (stdlib only, read-only).

  console.py                     text, at most one line per lane
  console.py --html OUT          one static self-contained page (light and dark, no external resources) for a phone
  console.py --json              the same rows for tools
  options: [--stale-min 20] [--done-hours 24] [--heartbeats DIR] [--no-tokens] [--config F] [--now ISO]

Order: WAITING ON YOU, FAILED, STALLED, WAITING ON A GATE, RUNNING, DONE (done lanes older than
--done-hours are counted, not listed).
State per lane, from its journal (journal.py):
  waiting on you    last event is `wait --owner`
  waiting on a gate last event is `wait`
  stalled           running, and no event for more than N minutes (the lane's own --stale-min, else --stale-min)
  running | done | failed
Tokens are shown when the journal names a transcript that records usage: output tokens, and the
largest context one turn carried. Unknown is shown as "-", never as zero.

Heartbeat adapter (optional): --heartbeats DIR, or "console": {"heartbeats_dir": ...} in the project
config, reads one JSON file per lane with the fields lane, state (running|waiting|held|done|failed),
updated_at, and optionally host, model, last_action, waiting_on, ttl_min, step, total. A lane with
both a journal and a heartbeat is one row: the journal gives the story, the newer of the two stamps
gives the age. A heartbeat that waits is "on you" when waiting_on contains one of
"console": {"owner_words": [...]} (default: owner, approval).
Exit: 0 (a report never fails the caller) | 2 usage.
"""
import argparse
import html
import json
import os
import sys
import time
from pathlib import Path

if __package__:
    from . import journal
else:  # run as a script: its own directory is already first on sys.path
    import journal  # noqa: E402

ORDER = ["waiting-owner", "failed", "stalled", "waiting-gate", "running", "done"]
TITLES = {"waiting-owner": "WAITING ON YOU", "failed": "FAILED", "stalled": "STALLED", "waiting-gate": "WAITING ON A GATE",
          "running": "RUNNING", "done": "DONE"}
OWNER_WORDS = ("owner", "approval")


def _first_line(s, n=160):
    s = " ".join(str(s or "").split())
    return s if len(s) <= n else s[: n - 1] + "…"


def usage_for(path, root, enabled=True):
    """Token totals for a transcript, cached by size and mtime beside the journals."""
    if not enabled or not path:
        return None
    try:
        st = os.stat(path)
    except OSError:
        return None
    cache_file = root / ".usage_cache.json"
    try:
        cache = json.loads(cache_file.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        cache = {}
    key = f"{path}|{st.st_size}|{int(st.st_mtime)}"
    if key not in cache:
        cache = {k: v for k, v in cache.items() if not k.startswith(f"{path}|")}
        cache[key] = journal.transcript_usage(path)
        try:
            journal._write_atomic(cache_file, json.dumps(cache))
        except OSError:
            pass
    return cache[key] or None


def journal_rows(root, now, stale_min, tokens=True):
    rows = []
    for lane in journal.lanes(root):
        s = journal.summarize(journal.read(lane, root))
        state = s["state"]
        t = journal.parse_ts(s.get("last_ts"))
        age = None if t is None else max(0, int(now - t))
        limit = float(s.get("stale_min") or stale_min) * 60
        if state == "running" and (age is None or age > limit):
            state = "stalled"
        err, w, f = s["last_error"], s["waiting"], s["inflight"]
        if state == "failed":
            last = "failed: " + (err.get("why") or err.get("text") or "") if err else "failed"
        elif w:
            last = w.get("on", "")
        elif state == "done":
            last = (s["result"] or {}).get("result", "")
        elif state == "stalled" and err and err.get("ts", "") >= (s["steps"][-1]["ts"] if s["steps"] else ""):
            last = "stopped by: " + (err.get("text") or err.get("why") or "")
        elif f:
            last = "in flight: " + f.get("what", "")
        else:
            last = s["steps"][-1].get("what", "") if s["steps"] else "started"
        rows.append({"lane": s["lane"] or lane, "state": state, "node": s.get("node"), "tool": s.get("tool"), "model": s.get("model"),
                     "last": _first_line(last), "last_ts": s.get("last_ts"), "age_s": age, "steps": len(s["steps"]),
                     "epoch": s["epoch"], "tokens": usage_for(s.get("transcript"), root, tokens), "source": "journal"})
    return rows


def heartbeat_rows(hb_dir, now, stale_min, owner_words=OWNER_WORDS):
    rows = []
    d = Path(hb_dir).expanduser()
    for p in sorted(d.glob("*.json")) if d.is_dir() else []:
        try:
            h = json.loads(p.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if not isinstance(h, dict) or not h.get("lane"):
            continue
        t = journal.parse_ts(h.get("updated_at"))
        age = None if t is None else max(0, int(now - t))
        raw, on = h.get("state", "running"), str(h.get("waiting_on") or "")
        if raw in ("waiting", "held"):
            state = "waiting-owner" if any(w.lower() in on.lower() for w in owner_words) else "waiting-gate"
        elif raw in ("done", "failed"):
            state = raw
        else:
            state = "stalled" if age is None or age > float(h.get("ttl_min") or stale_min) * 60 else "running"
        step = f" ({h['step']}/{h['total']})" if h.get("total") else ""
        rows.append({"lane": h["lane"], "state": state, "node": h.get("host"), "tool": None, "model": h.get("model"),
                     "last": _first_line(on if state.startswith("waiting") and on else str(h.get("last_action") or "") + step),
                     "last_ts": h.get("updated_at"), "age_s": age, "steps": None, "epoch": None, "tokens": None, "source": "heartbeat"})
    return rows


def collect(root, hb_dir=None, now=None, stale_min=20.0, owner_words=OWNER_WORDS, tokens=True):
    now = time.time() if now is None else now
    rows = {r["lane"]: r for r in journal_rows(root, now, stale_min, tokens)}
    for h in heartbeat_rows(hb_dir, now, stale_min, owner_words) if hb_dir else []:
        r = rows.get(h["lane"])
        if r is None:
            rows[h["lane"]] = h
            continue
        r["source"] = "journal+heartbeat"
        r["node"] = r["node"] or h["node"]
        if h["age_s"] is not None and (r["age_s"] is None or h["age_s"] < r["age_s"]):  # the heartbeat is fresher: the lane is alive
            r["age_s"], r["last_ts"] = h["age_s"], h["last_ts"]
            if r["state"] == "stalled" and h["state"] == "running":
                r["state"] = "running"
    out = sorted(rows.values(), key=lambda r: (ORDER.index(r["state"]) if r["state"] in ORDER else 99,
                                               r["age_s"] if r["age_s"] is not None else 1e12, r["lane"]))
    return out


def fmt_age(s):
    if s is None:
        return "?"
    return f"{s}s" if s < 120 else f"{s // 60}m" if s < 7200 else f"{s // 3600}h" if s < 172800 else f"{s // 86400}d"


def fmt_tokens(t):
    if not t:
        return "-"
    k = lambda n: f"{n / 1e6:.1f}M" if n >= 1e6 else f"{n / 1e3:.0f}k"  # noqa: E731
    return f"{k(t['out'])} out, {k(t['peak_ctx'])} ctx"


def split_done(rows, done_hours):
    shown = [r for r in rows if r["state"] != "done" or (r["age_s"] is not None and r["age_s"] <= done_hours * 3600)]
    return shown, len(rows) - len(shown)


def counts(rows):
    return {s: sum(r["state"] == s for r in rows) for s in ORDER}


def headline(rows):
    c = counts(rows)
    words = {"waiting-owner": "waiting on you", "failed": "failed", "stalled": "stalled", "waiting-gate": "waiting on a gate",
             "running": "running", "done": "done"}
    return f"{len(rows)} lane{'' if len(rows) == 1 else 's'}: " + ", ".join(f"{c[s]} {words[s]}" for s in ORDER if c[s]) if rows else "no lanes recorded"


def render_text(rows, now, done_hours=24.0, width=170):
    shown, hidden = split_done(rows, done_hours)
    L = [f"CONSOLE {time.strftime('%Y-%m-%d %H:%M %Z', time.localtime(now))} | {headline(rows)}"]
    for state in ORDER:
        part = [r for r in shown if r["state"] == state]
        if state == "waiting-owner" and not part:
            L += ["", "WAITING ON YOU (0): nothing"]
        if not part:
            continue
        L += ["", f"{TITLES[state]} ({len(part)})"]
        for r in part:
            who = "/".join(x for x in (r.get("node"), r.get("tool") or r.get("model")) if x) or "-"
            head = f"  {r['lane'][:34]:<34} {who[:22]:<22} {fmt_age(r['age_s']):>4}  {(str(r['steps']) + ' st') if r['steps'] is not None else '':>6}  {fmt_tokens(r['tokens']):<18} "
            L.append(head + _first_line(r["last"], max(20, width - len(head))))
    if hidden:
        L += ["", f"({hidden} done lanes older than {done_hours:g} h not listed)"]
    return "\n".join(L) + "\n"


CSS = """
:root{color-scheme:light dark;--bg:#f6f5f2;--card:#fff;--ink:#1c1b19;--dim:#6b6860;--line:#e2dfd8;
--you:#b3261e;--fail:#b3261e;--stall:#9a5b00;--gate:#5b5bd6;--run:#1f7a4d;--done:#6b6860}
@media (prefers-color-scheme:dark){:root{--bg:#141413;--card:#1e1e1c;--ink:#ecebe6;--dim:#9c998f;--line:#32312d;
--you:#ff8a80;--fail:#ff8a80;--stall:#f0b35a;--gate:#a5a5ff;--run:#6fd3a0;--done:#9c998f}}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--ink);font:15px/1.45 -apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,sans-serif}
main{max-width:860px;margin:0 auto;padding:20px 16px 48px}h1{font-size:19px;margin:0 0 2px}
.sub{color:var(--dim);font-size:13px;margin:0 0 18px}h2{font-size:12px;letter-spacing:.08em;margin:26px 0 8px;display:flex;gap:8px;align-items:center}
h2 i{width:9px;height:9px;border-radius:50%;display:inline-block}.n{color:var(--dim);font-weight:400}
.lane{background:var(--card);border:1px solid var(--line);border-left-width:3px;border-radius:8px;padding:10px 12px;margin:0 0 8px}
.top{display:flex;justify-content:space-between;gap:12px;align-items:baseline}.name{font-weight:600;overflow-wrap:anywhere}
.age{color:var(--dim);font-size:13px;white-space:nowrap;font-variant-numeric:tabular-nums}
.last{margin:4px 0 6px;overflow-wrap:anywhere}.meta{color:var(--dim);font-size:12.5px;display:flex;flex-wrap:wrap;gap:4px 14px}
.empty{color:var(--dim);margin:0 0 8px}footer{color:var(--dim);font-size:12px;margin-top:28px}
"""
VAR = {"waiting-owner": "you", "failed": "fail", "stalled": "stall", "waiting-gate": "gate", "running": "run", "done": "done"}


def render_html(rows, now, done_hours=24.0, title="Lanes"):
    e = html.escape
    shown, hidden = split_done(rows, done_hours)
    stamp = time.strftime("%Y-%m-%d %H:%M %Z", time.localtime(now))
    out = ["<!doctype html>", '<html lang="en"><head><meta charset="utf-8">',
           '<meta name="viewport" content="width=device-width,initial-scale=1">',
           f"<title>{e(title)}</title><style>{CSS}</style></head><body><main>",
           f"<h1>{e(title)}</h1>", f'<p class="sub">{e(headline(rows))}. As of {e(stamp)}.</p>']
    for state in ORDER:
        part = [r for r in shown if r["state"] == state]
        if not part and state != "waiting-owner":
            continue
        out.append(f'<h2><i style="background:var(--{VAR[state]})"></i>{e(TITLES[state])} <span class="n">{len(part)}</span></h2>')
        if not part:
            out.append('<p class="empty">Nothing is waiting on you.</p>')
        for r in part:
            meta = [x for x in (r.get("node"), r.get("tool"), r.get("model")) if x]
            if r["steps"] is not None:
                meta.append(f"{r['steps']} step{'' if r['steps'] == 1 else 's'}")
            if r.get("epoch") and r["epoch"] > 1:
                meta.append(f"taken over {r['epoch'] - 1}x")
            if r["tokens"]:
                meta.append(fmt_tokens(r["tokens"]))
            out.append(f'<div class="lane" style="border-left-color:var(--{VAR[state]})"><div class="top"><span class="name">{e(r["lane"])}</span>'
                       f'<span class="age">{e(fmt_age(r["age_s"]))} ago</span></div><div class="last">{e(r["last"] or "")}</div>'
                       f'<div class="meta">{"".join(f"<span>{e(str(m))}</span>" for m in meta)}</div></div>')
    foot = f"{hidden} done lanes older than {done_hours:g} h are not listed. " if hidden else ""
    out.append(f"<footer>{e(foot)}Static HTML snapshot generated by lanepost console --html.</footer></main></body></html>")
    return "\n".join(out) + "\n"


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--html")
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--stale-min", type=float)
    ap.add_argument("--done-hours", type=float, default=24.0)
    ap.add_argument("--heartbeats")
    ap.add_argument("--no-tokens", action="store_true")
    ap.add_argument("--config")
    ap.add_argument("--now")
    ap.add_argument("--title", default="Lanes")
    a = ap.parse_args(argv)
    cfg = journal.load_config(a.config)
    cc = cfg.get("console") or {}
    now = journal.parse_ts(a.now) if a.now else time.time()
    if now is None:
        print("console: --now must be an ISO UTC time", file=sys.stderr)
        return 2
    root = journal.state_dir(cfg)
    stale_min = a.stale_min if a.stale_min is not None else cc.get("stale_min")
    if stale_min is None:
        stale_min = 20.0
    rows = collect(root, a.heartbeats or cc.get("heartbeats_dir"), now, stale_min,
                   tuple(cc.get("owner_words") or OWNER_WORDS), not a.no_tokens)
    if a.html:
        p = Path(a.html)
        journal._write_atomic(p, render_html(rows, now, a.done_hours, a.title))  # unpredictable temp + os.replace
        print(f"console: wrote {p} ({headline(rows)})")
    if a.json:
        print(json.dumps({"generated": journal.now_iso(now), "journal_dir": str(root), "counts": counts(rows), "lanes": rows}, indent=1))
    elif not a.html:
        print(render_text(rows, now, a.done_hours), end="")
    return 0


if __name__ == "__main__":
    sys.exit(main())
