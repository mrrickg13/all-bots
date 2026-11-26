"""Each watched trader's OWN account return since the bot started, from eToro's daily gains.

Answers "is my copy lagging because of time or because of structure?":
  trader also flat since start  -> it's time (their recent stretch was quiet too)
  trader up, my copies flat     -> it's structure (sizing, old book, filters, the stop)

eToro: GET /api/v2/portfolios/{username}/gain/daily?minDate=&maxDate=
gains are decimal fractions (0.06 = 6%). Stored per day so any window can be compounded.

  python3 main.py trader-gains     # refresh now and print the comparison
"""
from datetime import date, datetime, timedelta, timezone

import config
from etoro import AuthError, OptedOut
from watchdog import alive

SCHEMA = """CREATE TABLE IF NOT EXISTS trader_gain (
  username TEXT, date TEXT, gain REAL, PRIMARY KEY (username, date))"""
REFRESH_HOURS = 6


def ensure(c):
    c.execute(SCHEMA)


def start_date(db):
    """Window start: TRADER_GAIN_START, else the day of this bot's first copied trade."""
    if config.TRADER_GAIN_START:
        return config.TRADER_GAIN_START
    r = db.q("SELECT MIN(entry_ts) t FROM positions WHERE username<>'form4'")[0]["t"]
    return r[:10] if r else date.today().isoformat()


def traders(db):
    return [r["username"] for r in db.q(
        "SELECT username FROM watchlist WHERE active=1 "
        "UNION SELECT DISTINCT username FROM positions WHERE username<>'form4'")]


def refresh(db, api, force=False):
    """Fetch daily gains for every watched/copied trader. Cheap: one call per trader."""
    last = db.get("trader_gain_ts")
    if not force and last and (datetime.now(timezone.utc) - datetime.fromisoformat(last)).total_seconds() < REFRESH_HOURS * 3600:
        return 0
    start = start_date(db)
    today = date.today().isoformat()
    n, fails = 0, []
    for u in traders(db):
        alive()
        have = db.q("SELECT MAX(date) d FROM trader_gain WHERE username=?", (u,))[0]["d"]
        # re-pull the last few days each time: eToro restates the latest day after the close
        frm = start if not have else min(have, (date.fromisoformat(today) - timedelta(days=5)).isoformat())
        frm = max(frm, start)
        try:
            pts = api.gain_history(u, frm, today)
        except AuthError:
            raise
        except OptedOut:
            fails.append(f"{u} (hidden)")
            continue
        except Exception as e:
            fails.append(f"{u} ({str(e)[:60]})")
            continue
        for d, g in pts:
            db.x("INSERT INTO trader_gain(username,date,gain) VALUES(?,?,?) "
                 "ON CONFLICT(username,date) DO UPDATE SET gain=excluded.gain", (u, d, g))
        n += 1
    db.set("trader_gain_ts", datetime.now(timezone.utc).isoformat(timespec="seconds"))
    if fails:
        db.log(f"Trader gains: {n} updated, {len(fails)} failed: {', '.join(fails[:5])}", "warn")
    return n


def since(db, username, start):
    """Compounded return of the trader's own account after START's close to the latest day
    (same window as bench_since, which starts from START's closing price)."""
    rows = db.q("SELECT gain FROM trader_gain WHERE username=? AND date>? ORDER BY date", (username, start))
    if not rows:
        return None
    acc = 1.0
    for r in rows:
        acc *= 1 + (r["gain"] or 0)
    return acc - 1


def bench_since(db, start):
    """Benchmark (QQQ) return over the same window, for reference."""
    import prices
    key = f"bench_start:{config.BENCH}:{start}"
    p0 = db.get(key)
    if p0 is None:
        v = prices.price_at(config.BENCH, f"{start}T20:00:00+00:00")   # that day's close
        if v:
            db.set(key, v)
            p0 = v
    last = db.get("bench_last")
    return (float(last) / float(p0) - 1) if p0 and last else None
