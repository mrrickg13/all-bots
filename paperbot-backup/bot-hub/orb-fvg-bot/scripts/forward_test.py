#!/usr/bin/env python3
"""Daily forward test for the 30s sweep/IFVG model.

Each run: find NY sessions (02:30-11:30 ET) that Databento has published but we
haven't processed, download their 1-second bars (~$0.20/day), replay them through
the SAME engine as the backtest, and journal the trades. Results show up in the
hub tab via data-sweep-ifvg-30s-fwd/status.json.

  python scripts/forward_test.py --since 2026-11-30          # first run
  python scripts/forward_test.py                             # later runs (timer)
  python scripts/forward_test.py --dry-run                   # show what it would buy
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from datetime import date, datetime, timedelta
from pathlib import Path

import pandas as pd

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from orbfvg.engine import NY  # noqa: E402
from orbfvg.feeds import csv_bars  # noqa: E402
from orbfvg.journal import Journal  # noqa: E402
from orbfvg.stats import summarize  # noqa: E402
from orbfvg.sweep import SweepConfig, SweepEngine  # noqa: E402

DATASET = "GLBX.MDP3"
WIN = ("02:30", "11:30")


def session_bounds(d: date) -> tuple[pd.Timestamp, pd.Timestamp]:
    s = pd.Timestamp(f"{d} {WIN[0]}", tz=NY)
    e = pd.Timestamp(f"{d} {WIN[1]}", tz=NY)
    return s.tz_convert("UTC"), e.tz_convert("UTC")


def fetch_day(client, d: date, symbol: str, out: Path, max_cost: float, dry: bool) -> str:
    s, e = session_bounds(d)
    q = dict(dataset=DATASET, symbols=[f"{symbol}.v.0"], stype_in="continuous",
             schema="ohlcv-1s", start=s.isoformat(), end=e.isoformat())
    cost = client.metadata.get_cost(**q)
    print(f"  {d}: ${cost:.3f}")
    if dry:
        return "dry"
    if cost > max_cost:
        raise SystemExit(f"  {d} costs ${cost:.2f} > --max-cost-per-day {max_cost}; stopping")
    df = client.timeseries.get_range(**q).to_df(price_type="float")
    if df.empty:
        return "empty"
    df = df[["open", "high", "low", "close", "volume"]]
    df.index = df.index.tz_convert(NY)
    df.index.name = "timestamp"
    out.parent.mkdir(parents=True, exist_ok=True)
    df.to_csv(out)
    return "ok"


def replay(cfg: SweepConfig, day_file: Path, warm_file: Path | None) -> tuple[list, list]:
    """Warm on the previous session (no trading), then trade the target session."""
    events: list = []
    live = {"on": False}

    def on(k, d):
        if live["on"]:
            events.append((k, d))

    eng = SweepEngine(cfg, on)
    if warm_file and warm_file.exists():
        cap = cfg.max_trades_per_day
        cfg.max_trades_per_day = 0
        for b in csv_bars(warm_file):
            eng.on_bar(b)
        cfg.max_trades_per_day = cap
    live["on"] = True
    for b in csv_bars(day_file):
        eng.on_bar(b)
    return eng.trades, events


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--config", default="configs/sweep_ifvg_30s.yaml")
    ap.add_argument("--since", help="first session date to process (YYYY-MM-DD); default = day after last processed, else yesterday")
    ap.add_argument("--symbol", default="NQ")
    ap.add_argument("--max-cost-per-day", type=float, default=1.0)
    ap.add_argument("--dry-run", action="store_true")
    a = ap.parse_args()

    os.chdir(ROOT)
    cfg = SweepConfig.load(a.config)
    out_dir = Path(cfg.data_dir + "-fwd")
    bars_dir = out_dir / "bars"
    state_p = out_dir / "processed.json"
    out_dir.mkdir(parents=True, exist_ok=True)
    state = json.loads(state_p.read_text()) if state_p.exists() else {}

    key = os.environ.get("DATABENTO_API_KEY")
    if not key:
        sys.exit("DATABENTO_API_KEY not set (put it in .env for the timer).")
    import databento as db
    client = db.Historical(key)
    avail_end = pd.Timestamp(client.metadata.get_dataset_range(DATASET)["end"])
    if avail_end.tzinfo is None:
        avail_end = avail_end.tz_localize("UTC")
    print(f"Databento {DATASET} available through {avail_end.tz_convert(NY):%Y-%m-%d %H:%M} ET")

    if a.since:
        d = date.fromisoformat(a.since)
    elif state:
        d = date.fromisoformat(max(state)) + timedelta(days=1)
    else:
        d = datetime.now(NY).date() - timedelta(days=1)

    j = Journal(out_dir, "paper")
    today = datetime.now(NY).date()
    last_status = None
    while d <= today:
        ds = str(d)
        if d.weekday() >= 5 or ds in state:
            d += timedelta(days=1)
            continue
        _, e = session_bounds(d)
        if e > avail_end:
            print(f"  {ds}: not published yet, will retry next run")
            break
        f = bars_dir / f"nq_1s_{ds}.csv"
        res = "ok" if f.exists() else fetch_day(client, d, a.symbol, f, a.max_cost_per_day, a.dry_run)
        if res == "dry":
            d += timedelta(days=1)
            continue
        if res == "empty":
            print(f"  {ds}: no bars (holiday)")
            state[ds] = {"trades": 0, "r": 0.0, "note": "no data"}
        else:
            prev = sorted(bars_dir.glob("nq_1s_*.csv"))
            prev = [p for p in prev if p.stem[-10:] < ds]
            trades, events = replay(cfg, f, prev[-1] if prev else None)
            j.db.execute("DELETE FROM trades WHERE mode='paper' AND date=?", [ds])
            j.db.commit()
            for k, data in events:
                j.event(k, data)
            day_r = round(sum(t.r_multiple for t in trades), 3)
            state[ds] = {"trades": len(trades), "r": day_r}
            for t in trades:
                print(f"    {t.side} {t.entry_time[11:19]} {t.entry} -> {t.exit} {t.reason} {t.r_multiple:+.2f}R")
            print(f"  {ds}: {len(trades)} trade(s), {day_r:+.2f}R")
            last_status = (ds, len(trades), day_r)
        state_p.write_text(json.dumps(state, indent=1, sort_keys=True))
        d += timedelta(days=1)

    if a.dry_run:
        return
    days = sorted(state)
    j.write_status({
        "bot": "sweep-30s-fwd", "updated": datetime.now(NY).isoformat(timespec="seconds"),
        "symbol": cfg.symbol, "or_high": None, "or_low": None, "breakout": 0, "position": None,
        "last_session": days[-1] if days else None,
        "trades_today": last_status[1] if last_status else (state[days[-1]]["trades"] if days else 0),
        "day_r": last_status[2] if last_status else (state[days[-1]]["r"] if days else 0.0),
        "sessions": len(days),
        "all_time": summarize(j.all_trades()),
    })


if __name__ == "__main__":
    main()
