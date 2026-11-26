"""Last-trade prices for US tickers, plus a market-hours check."""
import json
import random
import urllib.parse
import urllib.request
from datetime import datetime, time as dtime
from zoneinfo import ZoneInfo

import config

ET = ZoneInfo("America/New_York")
# NYSE full-day closures, 2026-2027
HOLIDAYS = {
    "2026-01-01", "2026-01-19", "2026-02-16", "2026-04-03", "2026-05-25", "2026-06-19",
    "2026-07-03", "2026-09-07", "2026-11-26", "2026-12-25",
    "2027-01-01", "2027-01-18", "2027-02-15", "2027-03-26", "2027-05-31", "2027-06-18",
    "2027-07-05", "2027-09-06", "2027-11-25", "2027-12-24",
}


def market_open(now=None):
    if config.MOCK:
        return True
    now = (now or datetime.now(ET)).astimezone(ET)
    if now.weekday() >= 5 or now.strftime("%Y-%m-%d") in HOLIDAYS:
        return False
    return dtime(9, 30) <= now.time() < dtime(16, 0)


_mock_px = {}


def get_price(symbol):
    """Return latest price or None."""
    if config.MOCK:
        p = _mock_px.get(symbol) or random.Random(symbol).uniform(30, 400)
        p *= 1 + random.gauss(0, 0.01)
        _mock_px[symbol] = p
        return round(p, 2)
    for host in ("query1", "query2"):
        url = (f"https://{host}.finance.yahoo.com/v8/finance/chart/"
               f"{urllib.parse.quote(symbol)}?interval=1m&range=1d")
        req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
        try:
            with urllib.request.urlopen(req, timeout=15) as r:
                data = json.loads(r.read())
            px = data["chart"]["result"][0]["meta"].get("regularMarketPrice")
            if px:
                return float(px)
        except Exception:
            continue
    return None


_hist = {}   # symbol -> (fetched_at, [(epoch, close)])


def price_at(symbol, ts_iso):
    """Close of the hourly bar covering an ISO timestamp (last ~60 days). None if unknown."""
    import time
    from datetime import datetime as _dt
    when = _dt.fromisoformat(ts_iso).timestamp()
    if config.MOCK:
        return get_price(symbol)
    got = _hist.get(symbol)
    if not got or time.time() - got[0] > 3600 or when > got[1][-1][0] + 3600:
        bars = []
        for host in ("query1", "query2"):
            url = (f"https://{host}.finance.yahoo.com/v8/finance/chart/"
                   f"{urllib.parse.quote(symbol)}?interval=60m&range=60d")
            req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
            try:
                with urllib.request.urlopen(req, timeout=20) as r:
                    res = json.loads(r.read())["chart"]["result"][0]
                closes = res["indicators"]["quote"][0]["close"]
                bars = [(t, c) for t, c in zip(res["timestamp"], closes) if c]
                break
            except Exception:
                continue
        if not bars:
            return None
        got = _hist[symbol] = (time.time(), bars)
    best = None
    for t, c in got[1]:          # hourly bars are stamped at their start
        if t <= when:
            best = c
        else:
            break
    return best


def daily(symbol, days):
    """[(epoch, open, high, low, close)] daily bars for roughly the last `days` days. [] on failure."""
    import time
    p2 = int(time.time()) + 86400
    p1 = p2 - int((days + 5) * 86400)
    for host in ("query1", "query2"):
        url = (f"https://{host}.finance.yahoo.com/v8/finance/chart/"
               f"{urllib.parse.quote(symbol)}?period1={p1}&period2={p2}&interval=1d")
        req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
        try:
            with urllib.request.urlopen(req, timeout=20) as r:
                res = json.loads(r.read())["chart"]["result"][0]
            q = res["indicators"]["quote"][0]
            return [(t, o, h, l, c) for t, o, h, l, c in
                    zip(res["timestamp"], q["open"], q["high"], q["low"], q["close"]) if o and h and l and c]
        except Exception:
            continue
    return []


def period_return(symbol, days):
    """Fractional price return over the last `days` calendar days. None if unknown."""
    if config.MOCK:
        return 0.0
    bars = daily(symbol, days)
    return bars[-1][4] / bars[0][4] - 1 if len(bars) > 5 else None
