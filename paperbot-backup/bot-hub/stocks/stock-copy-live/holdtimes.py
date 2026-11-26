"""How long do the watched eToro traders hold their positions?

  python3 holdtimes.py            # all lots
  python3 holdtimes.py --us       # US stocks/ETFs only (what the bot copies)
  python3 holdtimes.py --long     # long positions only
  python3 holdtimes.py --csv out.csv   # dump every completed hold

Completed holds = open time (from eToro) -> first poll where the lot was gone.
Open positions  = how long current holdings have been held so far (a lower bound).
"""
import argparse
import csv
import sqlite3
import statistics
from datetime import datetime, timezone

import config

BUCKETS = [(1, "< 1 day"), (7, "1-7 days"), (30, "1-4 weeks"), (90, "1-3 months"),
           (365, "3-12 months"), (float("inf"), "1 year +")]


def ts(s):
    if not s:
        return None
    s = s.replace("Z", "+00:00")
    try:
        t = datetime.fromisoformat(s)
    except ValueError:  # e.g. more than 6 fractional digits
        head, _, tail = s.partition(".")
        tz = "+00:00" if "+" not in tail and "-" not in tail else tail[-6:]
        t = datetime.fromisoformat(head + tz)
    return t if t.tzinfo else t.replace(tzinfo=timezone.utc)


def days(a, b):
    return (b - a).total_seconds() / 86400


def fmt(d):
    if d is None:
        return "-"
    if d < 1:
        return f"{d * 24:.1f}h"
    return f"{d:.1f}d"


def summary(xs):
    if not xs:
        return None
    xs = sorted(xs)
    q = statistics.quantiles(xs, n=4) if len(xs) >= 4 else [xs[0], statistics.median(xs), xs[-1]]
    return {"n": len(xs), "median": statistics.median(xs), "mean": statistics.fmean(xs),
            "p25": q[0], "p75": q[-1]}


def bucket_line(xs):
    out, lo = [], 0
    for hi, name in BUCKETS:
        n = sum(1 for x in xs if lo <= x < hi)
        lo = hi
        out.append(f"{name}: {n} ({n / len(xs):.0%})")
    return "  ".join(out)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--us", action="store_true", help="US stocks/ETFs only")
    ap.add_argument("--long", action="store_true", help="long positions only")
    ap.add_argument("--csv", help="write completed holds to this CSV file")
    ap.add_argument("--db", default=config.DB_PATH)
    a = ap.parse_args()

    c = sqlite3.connect(a.db)
    c.row_factory = sqlite3.Row
    try:
        rows = c.execute("SELECT * FROM lots").fetchall()
    except sqlite3.OperationalError:
        print("No lot history yet - install the updated copier and let it poll for a while.")
        return
    rows = [r for r in rows if (not a.us or r["us"]) and (not a.long or r["is_buy"])]
    now = datetime.now(timezone.utc)

    done, open_, per = [], [], {}
    for r in rows:
        o = ts(r["open_ts"])
        if not o:
            continue
        p = per.setdefault(r["username"], {"done": [], "open": []})
        if r["closed_seen"]:
            d = days(o, ts(r["closed_seen"]))
            done.append((r, d))
            p["done"].append(d)
        else:
            d = days(o, now)
            open_.append(d)
            p["open"].append(d)

    scope = " (US only)" if a.us else ""
    scope += " (longs only)" if a.long else ""
    print(f"Lots tracked{scope}: {len(rows)}  |  completed holds: {len(done)}  |  still open: {len(open_)}")
    if rows:
        first = min(ts(r["first_seen"]) for r in rows)
        print(f"Watching since {first:%Y-%m-%d %H:%M} UTC ({days(first, now):.1f} days) - "
              "short windows over-count quick trades; long holds haven't had time to close yet.\n")

    s = summary([d for _, d in done])
    if s:
        print(f"COMPLETED HOLDS  median {fmt(s['median'])}  mean {fmt(s['mean'])}  "
              f"middle half {fmt(s['p25'])} - {fmt(s['p75'])}")
        print("  " + bucket_line([d for _, d in done]) + "\n")
    else:
        print("COMPLETED HOLDS  none yet - check back after a few trading days.\n")

    s = summary(open_)
    if s:
        print(f"CURRENTLY OPEN   median age {fmt(s['median'])}  mean {fmt(s['mean'])}  (still running, so a lower bound)")
        print("  " + bucket_line(open_) + "\n")

    print(f"{'trader':<22}{'closed':>7}{'median hold':>13}{'open':>7}{'median age':>12}")
    order = sorted(per.items(), key=lambda kv: -len(kv[1]["done"]))
    for u, p in order:
        md = statistics.median(p["done"]) if p["done"] else None
        mo = statistics.median(p["open"]) if p["open"] else None
        print(f"{u[:21]:<22}{len(p['done']):>7}{fmt(md):>13}{len(p['open']):>7}{fmt(mo):>12}")

    if a.csv:
        with open(a.csv, "w", newline="") as f:
            w = csv.writer(f)
            w.writerow(["username", "symbol", "us", "long", "leverage", "pct_of_book", "opened", "closed_seen", "hold_days"])
            for r, d in done:
                w.writerow([r["username"], r["symbol"], r["us"], r["is_buy"], r["leverage"], r["pct"],
                            r["open_ts"], r["closed_seen"], round(d, 3)])
        print(f"\nWrote {len(done)} completed holds to {a.csv}")


if __name__ == "__main__":
    main()
