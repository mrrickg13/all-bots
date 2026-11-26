"""What would a stop or a time limit have done? Replays every copy on daily price bars.

Measurement only: reads the database, never changes a trade.

  python3 stopstudy.py                 # stops 10/15/20/25%, 30- and 45-day limits
  python3 stopstudy.py --stops 12,18 --days 21,60

For each rule the copy is sold at the rule's price if it triggers before the trader's own exit;
otherwise the real result stands (the trader's exit, or today's price if still open).
A stop triggers when a day's low touches it and fills at the stop, or at the open if the
stock gapped below it. The entry day itself only counts on its close.
"""
import sys
import time
from datetime import datetime, timedelta, timezone

import config
import prices
from db import DB


def arg(name, default):
    if name in sys.argv:
        return [float(x) for x in sys.argv[sys.argv.index(name) + 1].split(",") if x]
    return default


def day(ts):
    return datetime.fromtimestamp(ts, timezone.utc).date()


def replay(p, bars, stop_pct=None, max_days=None):
    """-> (return, triggered?)"""
    entry = p["entry"]
    actual = (p["exit"] or p["last"] or entry) / entry - 1
    d0 = datetime.fromisoformat(p["entry_ts"]).date()
    d1 = datetime.fromisoformat(p["exit_ts"]).date() if p["exit_ts"] else None
    stop_px = entry * (1 - stop_pct / 100) if stop_pct else None
    for t, o, h, l, c in bars:
        d = day(t)
        if d < d0 or (d1 and d >= d1):      # the trader's exit day belongs to the real result
            continue
        if stop_px:
            if d == d0:
                if c <= stop_px:
                    return c / entry - 1, True
            elif l <= stop_px:
                return min(o, stop_px) / entry - 1, True
        if max_days and d >= d0 + timedelta(days=max_days):
            return c / entry - 1, True
    return actual, False


def main():
    db = DB()
    pos = db.q("SELECT * FROM positions ORDER BY entry_ts")
    if not pos:
        print("no positions")
        return
    first = min(datetime.fromisoformat(p["entry_ts"]) for p in pos)
    span = (datetime.now(timezone.utc) - first).days + 10
    hist, missing = {}, []
    for sym in sorted({p["symbol"] for p in pos}):
        hist[sym] = prices.daily(sym, span)
        if not hist[sym]:
            missing.append(sym)
        time.sleep(0.2)
    pos = [p for p in pos if hist[p["symbol"]]]
    stops, days = arg("--stops", [10, 15, 20, 25]), arg("--days", [30, 45])
    rules = [("actual (follow trader)", None, None)]
    rules += [(f"stop -{s:g}%", s, None) for s in stops]
    rules += [(f"max {d:g} days", None, d) for d in days]
    rules += [(f"stop -{stops[min(1, len(stops) - 1)]:g}% + max {days[0]:g} days", stops[min(1, len(stops) - 1)], days[0])]

    cost = lambda p: p["qty"] * p["entry"]
    base = {p["id"]: replay(p, hist[p["symbol"]])[0] for p in pos}
    print(f"{len(pos)} copies since {first.date()}"
          + (f"  (no price history, left out: {', '.join(missing)})" if missing else ""))
    print(f"\n{'rule':<28}{'avg':>8}{'P/L $':>10}{'vs actual':>11}{'hit':>5}{'helped':>8}{'hurt':>6}")
    for name, s, d in rules:
        out = [(p, *replay(p, hist[p["symbol"]], s, d)) for p in pos]
        pnl = sum(cost(p) * r for p, r, _ in out)
        hit = [(p, r) for p, r, t in out if t]
        helped = sum(r > base[p["id"]] + 1e-9 for p, r in hit)
        hurt = sum(r < base[p["id"]] - 1e-9 for p, r in hit)
        print(f"{name:<28}{sum(r for _, r, _ in out) / len(out) * 100:>+7.2f}%{pnl:>+10.2f}"
              f"{pnl - sum(cost(p) * base[p['id']] for p in pos):>+11.2f}{len(hit):>5}{helped:>8}{hurt:>6}")
    print("\nhit = copies the rule would have sold early; helped / hurt = whether selling early beat"
          "\nwhat actually happened to that copy (the trader's exit, or today's price if still open).")


if __name__ == "__main__":
    main()
