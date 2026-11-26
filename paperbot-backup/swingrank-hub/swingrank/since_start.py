"""Would buying SwingRank's top picks on day one have made money?

Takes the top N from the first real SwingRank run (not today's list - that would be hindsight),
buys each at the NEXT trading day's open (the run finishes after the close), and marks it at the
latest close in the database. Compares with SPY and with the average stock SwingRank ranked
that day, over the same dates. Read-only.

  .venv/bin/python since_start.py               # top 50 from the first run
  .venv/bin/python since_start.py --top 25
  .venv/bin/python since_start.py --start 2026-10-23 --csv out/since_start.csv

Caveats: scored with the CURRENT weights file (the same snapshot, re-scored); before costs,
no stops; equal dollars in each stock.
"""
from __future__ import annotations

import argparse
import sqlite3

import numpy as np
import pandas as pd

from swingrank import storage
from swingrank.config import db_path


def first_run(con: sqlite3.Connection) -> str:
    """Earliest full run: skips demo runs and small test runs (under half the usual universe)."""
    rows = con.execute("SELECT asof, n_tickers, demo FROM runs ORDER BY asof").fetchall()
    if not rows:
        raise SystemExit("no runs in the database")
    big = max(n or 0 for _, n, _ in rows)
    for asof, n, demo in rows:
        if not demo and (n or 0) >= big / 2:
            return asof
    return rows[0][0]


def bars_since(con, start: str) -> tuple[pd.DataFrame, pd.DataFrame]:
    df = pd.read_sql("SELECT date, ticker, open, close FROM bars WHERE date >= ?", con, params=(start,))
    if df.empty:
        raise SystemExit(f"no bars on or after {start}")
    df["date"] = pd.to_datetime(df["date"])
    O = df.pivot(index="date", columns="ticker", values="open").sort_index()
    C = df.pivot(index="date", columns="ticker", values="close").sort_index()
    return O, C


def entry_exit(O: pd.DataFrame, C: pd.DataFrame, asof: str):
    """Entry = first trading day after asof (its open); exit = last date in the bars."""
    after = C.index[C.index > pd.Timestamp(asof)]
    if len(after) == 0:
        raise SystemExit(f"no trading days after {asof} in the bars yet")
    d_in, d_out = after[0], C.index[-1]
    entry = O.loc[d_in].where(O.loc[d_in] > 0, C.loc[d_in])     # fall back to close if open missing
    last = C.ffill().loc[d_out]
    return d_in, d_out, entry, last


def summarize(rets: pd.Series) -> dict:
    r = rets.dropna()
    return {"n": len(r), "avg": r.mean(), "median": r.median(), "win": (r > 0).mean() if len(r) else np.nan,
            "best": r.max(), "worst": r.min()}


def report(table: pd.DataFrame, O: pd.DataFrame, C: pd.DataFrame, asof: str, top: int, csv: str | None):
    ranked = table[table["rank"].notna()].sort_values("rank")
    if ranked.empty:                       # nothing passed the coverage rule (demo data): fall back to score
        ranked = table.sort_values("total", ascending=False).assign(rank=lambda d: np.arange(1, len(d) + 1))
    d_in, d_out, entry, last = entry_exit(O, C, asof)
    ret = (last / entry - 1).replace([np.inf, -np.inf], np.nan)

    picks = ranked.head(top).copy()
    picks["entry"] = entry.reindex(picks.index)
    picks["now"] = last.reindex(picks.index)
    picks["ret"] = ret.reindex(picks.index)
    spy = ret.get("SPY", np.nan)
    universe = ret.reindex(ranked.index)

    days = int(np.busday_count(d_in.date(), d_out.date())) + 1
    print(f"SwingRank first run: {asof}   bought {d_in:%Y-%m-%d} open  ->  marked {d_out:%Y-%m-%d} close"
          f"  ({days} trading days)\n")
    print(f"{'#':>3} {'ticker':<7}{'score':>6} {'entry':>9} {'now':>9} {'return':>8}  {'vs SPY':>7}")
    for t, r in picks.iterrows():
        rr = r["ret"]
        s = "   n/a" if pd.isna(rr) else f"{rr:+7.1%}"
        x = "      " if pd.isna(rr) or pd.isna(spy) else f"{rr - spy:+7.1%}"
        e = "" if pd.isna(r["entry"]) else f"{r['entry']:9.2f}"
        n = "" if pd.isna(r["now"]) else f"{r['now']:9.2f}"
        print(f"{int(r['rank']):>3} {t:<7}{r.get('total', np.nan):6.1f} {e:>9} {n:>9} {s:>8}  {x:>7}")

    print("\nEqual dollars in each stock, before costs:")
    print(f"  {'group':<26}{'n':>4}{'avg':>8}{'median':>8}{'up':>6}{'best':>8}{'worst':>8}")
    rows = []
    for label, n in (("Top 10", 10), ("Top 25", 25), (f"Top {top}", top)):
        if n > top:
            continue
        s = summarize(picks["ret"].head(n)); rows.append((label, s))
    rows.append((f"All ranked ({len(ranked)})", summarize(universe)))
    rows.append((f"Bottom {top}", summarize(ret.reindex(ranked.tail(top).index))))
    for label, s in rows:
        print(f"  {label:<26}{s['n']:>4}{s['avg']:+8.1%}{s['median']:+8.1%}{s['win']:6.0%}"
              f"{s['best']:+8.1%}{s['worst']:+8.1%}")
    if not pd.isna(spy):
        print(f"  {'SPY':<26}{'':>4}{spy:+8.1%}")

    top_avg = picks["ret"].mean()
    beat = (picks["ret"].dropna() > spy).mean() if not pd.isna(spy) else np.nan
    print()
    print(f"Answer: ${1000 * top:,.0f} split across the top {top} (${1000:,} each) would be "
          f"{'UP' if top_avg > 0 else 'DOWN'} {abs(top_avg):.1%} = ${1000 * top * top_avg:+,.0f}.")
    if not pd.isna(spy):
        print(f"        The same money in SPY: {spy:+.1%} = ${1000 * top * spy:+,.0f}.  "
              f"{beat:.0%} of the {top} picks beat SPY.")
    print(f"        Versus the average ranked stock ({universe.mean():+.1%}): "
          f"top {top} {'beat' if top_avg > universe.mean() else 'trailed'} it by {top_avg - universe.mean():+.1%}.")
    missing = picks["ret"].isna().sum()
    if missing:
        print(f"        {missing} pick(s) have no price after the start (delisted or not in the bars) - left out.")
    if days < 21:
        print(f"        Only {days} trading days: too short to say anything about edge; this is mostly market noise.")
    if csv:
        picks[["rank", "total", "entry", "now", "ret"]].to_csv(csv)
        print(f"\nsaved {csv}")


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--top", type=int, default=50)
    ap.add_argument("--start", help="run date to use (default: first real run)")
    ap.add_argument("--weights", help="weights file (default: current)")
    ap.add_argument("--csv")
    a = ap.parse_args(argv)
    con = storage.connect(db_path())
    try:
        asof = a.start or first_run(con)
        O, C = bars_since(con, asof)
    finally:
        con.close()
    from swingrank.ranking import rank
    table, _, _, _ = rank(asof=asof, weights=a.weights, with_delta=False)
    report(table, O, C, asof, a.top, a.csv)


if __name__ == "__main__":
    main()
