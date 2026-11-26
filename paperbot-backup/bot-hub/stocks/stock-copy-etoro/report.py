"""Paste-able results report for either bot.

  python3 report.py            # summary (paste it into chat)
  python3 report.py --csv      # also writes data/closed_positions.csv and data/open_positions.csv
"""
import csv
import statistics as st
import sys
from collections import Counter

import config
from dashboard import state
from db import DB


def fmt(x):
    return "   -   " if x is None else f"{x * 100:+6.2f}%"


def summary(label, rows):
    rs = [p["ret"] for p in rows]
    vs = [p["vs"] for p in rows if p["vs"] is not None]
    if not rs:
        return f"{label}: none"
    out = (f"{label}: n={len(rs)}  mean {fmt(st.fmean(rs))}  median {fmt(st.median(rs))}  "
           f"win {sum(r > 0 for r in rs) / len(rs):.0%}")
    if vs:
        out += f"  | vs {config.BENCH}: mean {fmt(st.fmean(vs))}  beat {sum(v > 0 for v in vs) / len(vs):.0%}"
    return out


def main():
    db = DB()
    s = state(db)
    closed = db.q("SELECT * FROM positions WHERE status='closed'")
    for p in closed:
        p["ret"] = p["exit"] / p["entry"] - 1
        p["vs"] = (p["ret"] - (p["bench_exit"] / p["bench_entry"] - 1)) \
            if p.get("bench_exit") and p.get("bench_entry") else None
    op = s["open"]
    first = db.q("SELECT MIN(entry_ts) t FROM positions")[0]["t"]
    print(f"ACCOUNT  equity {s['equity']:.2f} (start {config.START_CASH:g})  cash {s['cash']:.2f}  "
          f"open {len(op)}  first trade {first}  last poll {s['last_poll'] or s['form4_last_poll']}")
    print(f"SETTINGS ${config.COPY_SIZE:g}/copy  stop {config.STOP_LOSS_PCT:g}%  max open {config.MAX_OPEN}  "
          f"max/trader {config.MAX_PER_TRADER}  max/stock {config.MAX_SYMBOL_TOTAL}  max/industry {config.MAX_GROUP_PCT:g}%  bench {config.BENCH}")
    print(summary("CLOSED", closed))
    print(summary("OPEN  ", op))

    print("\nEXITS   ", ", ".join(f"{r['exit_reason']}: {r['n']} avg {r['a'] * 100:+.1f}%" for r in db.q(
        "SELECT exit_reason, COUNT(*) n, AVG(exit/entry-1) a FROM positions WHERE status='closed' GROUP BY 1")))
    sk = db.q("SELECT note FROM orders WHERE side='buy' AND status='skipped'")
    kinds = Counter(("account cap" if "account cap" in r["note"] else "trader cap" if "trader cap" in r["note"] else "industry cap" if "of equity" in r["note"]
                     else r["note"]) for r in sk)
    print("SKIPPED ", dict(kinds) or "none")

    print("\nEXPOSURE", ", ".join(f"{g['group']} {g['pct'] * 100:.0f}%" for g in s["groups"][:6]))

    print(f"\nBY TRADER{'':12}{'n':>4}{'open':>5}{'avg':>9}{'vs ' + config.BENCH:>9}{'beat':>6}{'P/L $':>8}"
          f"{'$ret':>9}{'acct':>9}   (acct = their own eToro account after {s['trader_start']} close)")
    for r in s["by_trader"]:
        print(f"  {r['username'][:18]:<19}{r['n']:>4}{r['open']:>5}{fmt(r['ret']):>9}{fmt(r['vs']):>9}"
              f"{r['beat']:>6.0%}{r['pnl']:>+8.2f}{fmt(r.get('ret_dollar')):>9}{fmt(r.get('acct')):>9}")
    if s.get("bench_since") is not None:
        print(f"  {config.BENCH} same window: {fmt(s['bench_since'])}   sizing: {config.COPY_SIZING}")

    for key, title in (("total", "SWINGRANK BUCKET"), ("ex", "SR W/O INSIDERS")):
        rows = s["sr"][key]
        if not rows or all(r["bucket"] == "untagged" for r in rows):
            continue
        print(f"\n{title:<21}{'n':>4}{'open':>5}{'avg':>9}{'vs ' + config.BENCH:>9}{'beat':>6}{'P/L $':>8}")
        for r in rows:
            beat = "    -" if r["beat"] is None else f"{r['beat']:>6.0%}"
            print(f"  {r['bucket']:<19}{r['n']:>4}{r['open']:>5}{fmt(r['ret']):>9}{fmt(r['vs']):>9}"
                  f"{beat:>6}{r['pnl']:>+8.2f}")
        cl = [p for p in closed if p.get("sr_bucket" if key == "total" else "sr_bucket_ex")]
        for b in ("top", "bottom"):
            sub = [p for p in cl if p.get("sr_bucket" if key == "total" else "sr_bucket_ex") == b]
            if sub:
                print("  " + summary(f"closed {b:<6}", sub))

    try:
        h = db.q("SELECT julianday(closed_seen) - julianday(substr(open_ts,1,19)) d FROM lots "
                 "WHERE closed_seen IS NOT NULL AND us=1 AND is_buy=1")
        d = sorted(r["d"] for r in h if r["d"] is not None)
        if d:
            print(f"\nTRADER HOLD TIMES (US longs): n={len(d)} median {st.median(d):.1f}d  "
                  f"p25 {d[len(d) // 4]:.1f}d  p75 {d[3 * len(d) // 4]:.1f}d")
    except Exception:
        pass

    if "--csv" in sys.argv:
        for name, rows in (("closed", closed), ("open", op)):
            path = f"{config.BASE}/data/{name}_positions.csv"
            (config.BASE / "data").mkdir(exist_ok=True)
            with open(path, "w", newline="") as f:
                if rows:
                    w = csv.DictWriter(f, fieldnames=list(rows[0].keys()))
                    w.writeheader()
                    w.writerows(rows)
            print("wrote", path)


if __name__ == "__main__":
    main()
