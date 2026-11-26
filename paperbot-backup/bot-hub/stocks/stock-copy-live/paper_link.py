"""Tie the live instance to the paper control.

  seed:    copy the paper bot's Form 4 history (seen filings + insider buys) into this DB once,
           before first start, so clusters have the same history and old filings don't re-fire.
  compare: signals this instance saw since it started, next to what the paper bot did with them
           (the stage-2 gate: same "would buy" decision as paper).
"""
import sqlite3
from datetime import datetime, timedelta

import prices


def _paper(path):
    c = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    c.row_factory = sqlite3.Row
    return c


def seed(db, paper_path):
    from form4 import SCHEMA
    db.c.executescript(SCHEMA)
    if db.q("SELECT 1 FROM signals LIMIT 1"):
        print("This DB already has signals - seed only a fresh instance.")
        return 1
    p = _paper(paper_path)
    seen = [tuple(r) for r in p.execute("SELECT acc, ts FROM form4_seen")]
    buys = [tuple(r) for r in p.execute(
        "SELECT acc,filed,ticker,issuer,owner,role,top_officer,txn_date,shares,price,value,plan FROM insider_buys")]
    p.close()
    with db.c:
        db.c.executemany("INSERT OR IGNORE INTO form4_seen(acc,ts) VALUES(?,?)", seen)
        db.c.executemany("INSERT OR IGNORE INTO insider_buys(acc,filed,ticker,issuer,owner,role,top_officer,txn_date,"
                         "shares,price,value,plan) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)", buys)
    db.set("seeded_from", f"{paper_path} {datetime.now().isoformat(timespec='seconds')}")
    db.log(f"Seeded from paper: {len(seen)} seen filings, {len(buys)} insider buys")
    print(f"Seeded {len(seen)} filings / {len(buys)} insider buys.")
    return 0


def compare(db, paper_path, days=14):
    live = db.q("SELECT s.id, s.ts, s.ticker, s.kind, o.status, o.note FROM signals s "
                "LEFT JOIN orders o ON o.username='form4' AND o.src_pid=s.id AND o.side='buy' ORDER BY s.id")
    p = _paper(paper_path)
    paper = [dict(r) for r in p.execute(
        "SELECT s.id, s.ts, s.ticker, s.kind, o.status, o.note FROM signals s "
        "LEFT JOIN orders o ON o.username='form4' AND o.src_pid=s.id AND o.side='buy' ORDER BY s.id")]
    held = {r[0] for r in p.execute("SELECT symbol FROM positions WHERE status='open'")}
    p.close()
    # window starts when this instance started (its first event), so paper signals from before
    # the live bot existed don't count as differences
    start = (db.q("SELECT MIN(ts) t FROM events")[0]["t"] or datetime.now().astimezone().isoformat())
    start = max(datetime.fromisoformat(start), datetime.now().astimezone() - timedelta(days=days))
    live = [r for r in live if datetime.fromisoformat(r["ts"]) >= start]
    paper = [r for r in paper if datetime.fromisoformat(r["ts"]) >= start]
    first = start.astimezone(prices.ET).strftime("%Y-%m-%d %H:%M ET")
    rows, same, diff = [], 0, 0
    keys = sorted({(r["ticker"]) for r in live} | {(r["ticker"]) for r in paper})
    for t in keys:
        lv = [r for r in live if r["ticker"] == t]
        pv = [r for r in paper if r["ticker"] == t]
        l_buy = any(r["status"] in ("dry_run", "filled", "partial", "pending") for r in lv)
        p_buy = any(r["status"] in ("filled", "pending") for r in pv)
        why = "; ".join((r["note"] or r["status"] or "") for r in lv if r["status"] == "skipped")
        if l_buy == p_buy:
            same += 1
            verdict = "same"
        else:
            diff += 1
            verdict = "DIFF"
            if not pv and t.replace(".", "-") in held:
                verdict = "diff (paper already holds it - expected)"
            elif why and ("MAX_ONE_SHARE" in why or "drift" in why or "no Webull quote" in why):
                verdict = f"diff (live rail: {why})"
        rows.append((t, "buy" if l_buy else ("skip" if lv else "-"), "buy" if p_buy else ("skip" if pv else "-"),
                     verdict))
    print(f"Signals since {first}: {len(rows)} tickers, {same} same, {diff} different\n")
    print(f"{'ticker':8} {'live':6} {'paper':6} verdict")
    for t, a, b, v in rows:
        print(f"{t:8} {a:6} {b:6} {v}")
    return 0 if diff == 0 else 1
