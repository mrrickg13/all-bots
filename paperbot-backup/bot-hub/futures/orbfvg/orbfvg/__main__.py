"""CLI.

  python -m orbfvg fetch --symbols QQQ SPY          # fill the cache from Alpaca (2016 → now)
  python -m orbfvg backtest --symbol QQQ --cross SPY
  python -m orbfvg demo                             # synthetic data, no key needed
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from datetime import datetime, timezone
from pathlib import Path

from . import __version__
from .config import instrument
from .report import render
from .sessions import build_days
from .store import Store
from .walkforward import cross_check, run_lab

HOME = Path(os.environ.get("ORBFVG_HOME", Path(__file__).resolve().parent.parent))


def load_env(path: Path) -> dict:
    env = {}
    if path.exists():
        for line in path.read_text().replace("\r", "").splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            env[k.strip()] = v.strip().strip('"').strip("'")
    return env


def cmd_fetch(a):
    from .alpaca import Alpaca, fetch, fetch_calendar
    env = load_env(HOME / ".env")
    client = Alpaca(env.get("ALPACA_API_KEY_ID", ""), env.get("ALPACA_API_SECRET_KEY", ""))
    store = Store(a.db)
    start = datetime.fromisoformat(a.start).replace(tzinfo=timezone.utc)
    try:
        n = fetch_calendar(store, client, a.start, datetime.now(timezone.utc).date().isoformat())
        print(f"calendar: {n} trading days")
    except Exception as e:  # calendar is a nice-to-have; fall back to approx early closes
        print(f"calendar fetch failed ({e}); will use approximate early-close rules")
    for sym in a.symbols:
        added = fetch(store, client, sym.upper(), start)
        print(f"{sym.upper()}: +{added} bars, {store.bar_count(sym.upper())} cached, {client.calls} API calls so far")
    store.close()


def _days(store: Store, symbol: str):
    rows = store.bar_array(symbol)
    if rows.size == 0:
        sys.exit(f"No cached bars for {symbol}. Run: python -m orbfvg fetch --symbols {symbol}")
    return build_days(rows, store.calendar() or None)


def _write(res, md, out: Path, tag: str):
    out.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d-%H%M")
    (out / f"{tag}-{stamp}.md").write_text(md)
    (out / f"{tag}-{stamp}.json").write_text(json.dumps(res, indent=1, default=str))
    print(md)
    print(f"\nSaved {out / f'{tag}-{stamp}.md'} and .json")


def cmd_backtest(a):
    store = Store(a.db)
    inst = instrument(a.symbol, a.commission)
    days, rep = _days(store, inst.symbol)
    print(f"{inst.symbol}: {rep.kept} clean days, dropped {rep.dropped}")
    res = run_lab(days, inst, min_train_trades=a.min_train_trades)
    cross = None
    if a.cross:
        cinst = instrument(a.cross)
        cdays, _ = _days(store, cinst.symbol)
        cross = cross_check(cdays, cinst, res["selected"], res["heldout"]["first"])
        res["cross_check"] = {"symbol": cinst.symbol, "rows": cross}
    md = render(res, rep, cross, a.cross and a.cross.upper())
    _write(res, md, Path(a.out), f"lab-{inst.symbol}")
    store.close()


def cmd_demo(a):
    from .synth import random_walk_rows
    inst = instrument("QQQ")
    days, rep = build_days(random_walk_rows(a.days), None)
    res = run_lab(days, inst, min_train_trades=30)
    md = render(res, rep)
    _write(res, md, Path(a.out), "demo-randomwalk")


def main(argv=None):
    ap = argparse.ArgumentParser(prog="orbfvg", description=f"ORB + FVG lab {__version__}")
    ap.add_argument("--db", default=str(HOME / "data" / "bars.sqlite"))
    sub = ap.add_subparsers(dest="cmd", required=True)

    f = sub.add_parser("fetch", help="download and cache Alpaca 1-min bars")
    f.add_argument("--symbols", nargs="+", default=["QQQ", "SPY"])
    f.add_argument("--start", default="2016-01-01")
    f.set_defaults(fn=cmd_fetch)

    b = sub.add_parser("backtest", help="walk-forward lab and report")
    b.add_argument("--symbol", default="QQQ")
    b.add_argument("--cross", default="SPY", help="cross-check symbol, or '' to skip")
    b.add_argument("--commission", type=float, default=None, help="$ per unit per side (futures)")
    b.add_argument("--min-train-trades", type=int, default=100)
    b.add_argument("--out", default=str(HOME / "reports"))
    b.set_defaults(fn=cmd_backtest)

    d = sub.add_parser("demo", help="run the lab on synthetic random-walk bars")
    d.add_argument("--days", type=int, default=400)
    d.add_argument("--out", default=str(HOME / "reports"))
    d.set_defaults(fn=cmd_demo)

    a = ap.parse_args(argv)
    a.fn(a)


if __name__ == "__main__":
    main()
