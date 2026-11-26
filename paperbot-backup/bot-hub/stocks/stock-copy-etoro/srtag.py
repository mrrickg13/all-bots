"""Shadow tags: where SwingRank ranked each stock when the bot bought it.

Tags are for measurement only - they NEVER change whether or how much the bot buys.
If SwingRank is down, the buy goes through untagged and a later pass fills the tag in
using the snapshot from before the buy (no peeking at later data).

Point in time: a fill on day D is tagged with the last SwingRank snapshot on or before
D-1 (the nightly run for D happens after the close, so it wasn't known when we bought).

  python3 main.py sr-tag      # tag every untagged position (old ones too) and print counts

Buckets: top / mid / bottom = the stock's score percentile that day in thirds,
unranked = not in SwingRank's ~1,500-stock universe, n/a = no snapshot that early / stale.
"""
import json
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import config

ET = ZoneInfo("America/New_York")
COLS = {"sr_bucket": "TEXT", "sr_pct": "REAL", "sr_total": "REAL", "sr_bucket_ex": "TEXT",
        "sr_pct_ex": "REAL", "sr_badges": "TEXT", "sr_asof": "TEXT", "sr_json": "TEXT"}
BUCKETS = ["top", "mid", "bottom", "unranked", "n/a"]
STALE_DAYS = 5             # snapshot more than this many days before the buy = n/a
_down_until = [0.0]        # after a failure, don't stall fills retrying for a few minutes


def enabled():
    return bool(config.SWINGRANK_URL)


def ensure_cols(c):
    have = {r[1] for r in c.execute("PRAGMA table_info(positions)")}
    for k, t in COLS.items():
        if k not in have:
            c.execute(f"ALTER TABLE positions ADD COLUMN {k} {t}")


def score_date(entry_ts):
    """Fill time (UTC ISO) -> the day whose snapshot we may use: the NY trading date minus one."""
    d = datetime.fromisoformat(entry_ts).astimezone(ET).date()
    return (d - timedelta(days=1)).isoformat()


class Unreachable(Exception):
    pass


def lookup(symbol, date):
    """dict from SwingRank's /api/score, or {'bucket': 'n/a', ...} when it has no snapshot that early.
    Raises Unreachable when SwingRank can't be asked right now."""
    url = (config.SWINGRANK_URL.rstrip("/") + "/api/score/" + urllib.parse.quote(symbol, safe="")
           + "?date=" + urllib.parse.quote(date))
    try:
        with urllib.request.urlopen(url, timeout=config.SWINGRANK_TIMEOUT) as r:
            res = json.loads(r.read())
    except urllib.error.HTTPError as e:
        if e.code == 404:
            return {"bucket": "n/a", "bucket_ex_sm": "n/a", "reason": "no snapshot that early"}
        raise Unreachable(f"HTTP {e.code}")
    except Exception as e:  # connection refused, timeout, bad JSON
        raise Unreachable(str(e))
    if (res.get("age_days") or 0) > STALE_DAYS:
        res = {**res, "bucket": "n/a", "bucket_ex_sm": "n/a", "pct": None, "pct_ex_sm": None,
               "reason": f"snapshot {res['age_days']}d old"}
    return res


def _save(db, pos_id, res):
    db.x("UPDATE positions SET sr_bucket=?, sr_pct=?, sr_total=?, sr_bucket_ex=?, sr_pct_ex=?, sr_badges=?, "
         "sr_asof=?, sr_json=? WHERE id=?",
         (res.get("bucket"), res.get("pct"), res.get("total"), res.get("bucket_ex_sm"), res.get("pct_ex_sm"),
          res.get("badges"), res.get("asof"), json.dumps(res), pos_id))


def tag(db, pos_id, symbol, entry_ts):
    """Tag one position. Never raises; returns the bucket or None if SwingRank was unreachable."""
    if not enabled() or time.time() < _down_until[0]:
        return None
    try:
        res = lookup(symbol, score_date(entry_ts))
    except Unreachable as e:
        _down_until[0] = time.time() + 300
        if db.get("sr_error") != str(e):
            db.log(f"SwingRank unreachable ({e}) - trades continue untagged, will retry", "warn")
        db.set("sr_error", str(e))
        return None
    except Exception as e:
        db.log(f"SwingRank tag failed for {symbol}: {e}", "warn")
        return None
    db.set("sr_error", "")
    _save(db, pos_id, res)
    return res.get("bucket")


def retry(db, limit=200):
    """Tag positions that are still untagged (SwingRank was down, or opened before tagging existed)."""
    if not enabled():
        return 0
    n = 0
    for p in db.q("SELECT id, symbol, entry_ts FROM positions WHERE sr_bucket IS NULL ORDER BY id LIMIT ?", (limit,)):
        if tag(db, p["id"], p["symbol"], p["entry_ts"]) is None:
            break
        n += 1
    return n


def summarize(rows, key="sr_bucket"):
    """Per-bucket results. rows need ret / vs / pnl-ish fields (see dashboard.state)."""
    out = []
    for b in BUCKETS + [None]:
        v = [p for p in rows if p.get(key) == b]
        if not v:
            continue
        vs = [p["vs"] for p in v if p.get("vs") is not None]
        out.append({"bucket": b or "untagged", "n": len(v),
                    "open": sum(p["status"] == "open" for p in v),
                    "closed": sum(p["status"] == "closed" for p in v),
                    "ret": round(sum(p["ret"] for p in v) / len(v), 6),
                    "vs": round(sum(vs) / len(vs), 6) if vs else None,
                    "beat": sum(x > 0 for x in vs) / len(vs) if vs else None,
                    "pnl": sum(p["qty"] * ((p["exit"] or p["last"] or p["entry"]) - p["entry"]) for p in v)})
    return out
