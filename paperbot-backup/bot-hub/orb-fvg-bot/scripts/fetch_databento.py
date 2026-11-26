#!/usr/bin/env python3
"""Download CME futures OHLCV bars from Databento into the bot's CSV format.

  export DATABENTO_API_KEY=db-xxxxxxxx
  python scripts/fetch_databento.py --symbol NQ --start 2026-08-01 --end 2026-11-25 --dry-run
  python scripts/fetch_databento.py --symbol NQ --start 2026-08-01 --end 2026-11-25 --out data/nq_1s.csv

Defaults: continuous front month by volume (NQ.v.0), 1-second bars, only
02:30-11:30 ET kept (covers the 03:00-04:00 range through the morning), so the
file stays small. Always run --dry-run first: it prints the cost without buying.
"""
from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

import pandas as pd

NY = "America/New_York"


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--symbol", default="NQ", help="root: NQ, ES, MNQ, MES")
    ap.add_argument("--start", required=True, help="YYYY-MM-DD")
    ap.add_argument("--end", required=True, help="YYYY-MM-DD (exclusive)")
    ap.add_argument("--schema", default="ohlcv-1s", help="ohlcv-1s | ohlcv-1m")
    ap.add_argument("--keep", default="02:30-11:30", help="ET window to keep, or 'all'")
    ap.add_argument("--out", default=None)
    ap.add_argument("--dry-run", action="store_true", help="print cost only")
    ap.add_argument("--max-cost", type=float, default=25.0, help="refuse if cost above this ($)")
    a = ap.parse_args()

    import databento as db
    key = os.environ.get("DATABENTO_API_KEY")
    if not key:
        sys.exit("Set DATABENTO_API_KEY first (Databento portal -> API keys).")
    client = db.Historical(key)
    sym = f"{a.symbol}.v.0"
    q = dict(dataset="GLBX.MDP3", symbols=[sym], stype_in="continuous", schema=a.schema,
             start=a.start, end=a.end)

    cost = client.metadata.get_cost(**q)
    print(f"{sym} {a.schema} {a.start} -> {a.end}: ${cost:,.2f}")
    if a.dry_run:
        return
    if cost > a.max_cost:
        sys.exit(f"Cost ${cost:.2f} is above --max-cost {a.max_cost}; raise it if you mean it.")

    out = Path(a.out or f"data/{a.symbol.lower()}_{a.schema.split('-')[1]}.csv")
    out.parent.mkdir(parents=True, exist_ok=True)
    tmp = out.with_suffix(".dbn.zst")
    client.timeseries.get_range(**q, path=str(tmp))          # streamed to disk, then converted
    store = db.DBNStore.from_file(str(tmp))

    first = True
    n = 0
    for chunk in store.to_df(price_type="float", count=500_000):
        df = chunk[["open", "high", "low", "close", "volume"]].copy()
        df.index = df.index.tz_convert(NY)
        if a.keep != "all":
            lo, hi = a.keep.split("-")
            df = df.between_time(lo, hi, inclusive="left")
        df.index.name = "timestamp"
        df.to_csv(out, mode="w" if first else "a", header=first)
        first = False
        n += len(df)
    tmp.unlink(missing_ok=True)
    print(f"wrote {n:,} bars -> {out}")


if __name__ == "__main__":
    main()
