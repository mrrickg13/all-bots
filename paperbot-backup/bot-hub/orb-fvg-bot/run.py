#!/usr/bin/env python3
"""Futures paper bots: ORB+FVG and PD-array/sweep/FVG ("sweep") engines.

  python run.py backtest --csv data/nq_1m.csv [--csv2 data/es_1m.csv] [--from 2025-01-01 --to 2025-12-31]
  python run.py sweep    --csv data/nq_1m.csv           # parameter grid for the selected engine
  python run.py paper                                    # live paper trading loop
  python run.py stats

Pick the strategy with --config (default config.yaml = ORB):
  python run.py --config configs/ict.yaml backtest --csv ...
"""
from __future__ import annotations

import argparse
import itertools
import json
from dataclasses import replace
from datetime import datetime
from pathlib import Path

import pandas as pd
import yaml

from orbfvg.config import Config
from orbfvg.engine import Engine, NY
from orbfvg.feeds import csv_bars, YFinanceFeed
from orbfvg.journal import Journal
from orbfvg.stats import summarize, print_summary
from orbfvg.sweep import SweepConfig, SweepEngine


def load_cfg(path):
    raw = yaml.safe_load(Path(path).read_text()) if path and Path(path).exists() else {}
    raw = raw or {}
    if raw.get("engine") == "sweep":
        return SweepConfig.from_dict(raw)
    return Config.load(path) if raw else Config()


def make_engine(cfg, on_event=None):
    return SweepEngine(cfg, on_event) if isinstance(cfg, SweepConfig) else Engine(cfg, on_event)


def _paired(csv, csv2, tz, start, end):
    main = csv_bars(csv, tz, start, end)
    if not csv2:
        for b in main:
            yield b, None
        return
    other = {b.ts: b for b in csv_bars(csv2, tz, start, end)}
    for b in main:
        yield b, other.get(b.ts)


def run_backtest(cfg, csv, tz, start=None, end=None, csv2=None):
    eng = make_engine(cfg)
    sweep = isinstance(eng, SweepEngine)
    for b, o in _paired(csv, csv2, tz, start, end):
        eng.on_bar(b, o) if sweep else eng.on_bar(b)
    return eng.trades, summarize(eng.trades)


def cmd_backtest(a, cfg):
    trades, s = run_backtest(cfg, a.csv, a.tz, a.start, a.end, a.csv2)
    name = "sweep" if isinstance(cfg, SweepConfig) else "ORB+FVG"
    print(f"\n{name} backtest — {cfg.symbol} ({a.config})")
    print_summary(s)
    if trades:
        out = Path(cfg.data_dir) / "backtest_trades.csv"
        out.parent.mkdir(parents=True, exist_ok=True)
        pd.DataFrame([t.to_dict() for t in trades]).to_csv(out, index=False)
        print(f"\n  trades -> {out}")


def cmd_sweep(a, cfg):
    if isinstance(cfg, SweepConfig):
        grid = {
            "pd_required": [True, False],
            "discount_max": [0.79, 1.0],
            "stop_mode": ["swing", "trigger"],
            "target_mode": ["swing", "fixed"],
        }
    else:
        grid = {
            "entry_mode": ["close", "retrace"],
            "breakout_tf_min": [1, 5],
            "htf_bias": ["off", "prior_close"],
            "extended_if_risk_under": [0.0, 30.0],
        }
    rows, keys = [], list(grid)
    for combo in itertools.product(*grid.values()):
        c = replace(cfg, **dict(zip(keys, combo)))
        if isinstance(c, SweepConfig) and not c.discount_max:
            continue
        _, s = run_backtest(c, a.csv, a.tz, a.start, a.end, a.csv2)
        rows.append({**dict(zip(keys, combo)), **{k: s.get(k) for k in
                     ("trades", "net_pnl", "win_rate", "profit_factor", "avg_r", "max_drawdown")}})
    df = pd.DataFrame(rows).sort_values("avg_r", ascending=False)
    print(df.to_string(index=False))
    out = Path(cfg.data_dir) / "sweep.csv"
    out.parent.mkdir(parents=True, exist_ok=True)
    df.to_csv(out, index=False)
    print(f"\n  -> {out}  (beware curve-fitting: confirm the winner on a held-out date range)")


def cmd_paper(a, cfg):
    j = Journal(cfg.data_dir, "paper")
    name = "sweep" if isinstance(cfg, SweepConfig) else "orb-fvg"

    def log(kind, data):
        j.event(kind, data)
        if kind != "skip":
            print(f"[{datetime.now(NY):%H:%M:%S}] {kind}: {json.dumps(data, default=str)}", flush=True)

    eng = make_engine(cfg, on_event=log)
    if getattr(cfg, "smt", "off") != "off":
        print("WARNING: smt is set but paper mode has no companion feed yet -> no SMT signals", flush=True)
    feed = YFinanceFeed(cfg.yf_ticker, cfg.poll_seconds)
    print(f"Paper bot up [{name}] — {cfg.symbol} via {cfg.yf_ticker} (yfinance is ~10 min delayed)", flush=True)

    def status():
        j.write_status({"bot": name, "updated": datetime.now(NY).isoformat(timespec="seconds"),
                        "symbol": cfg.symbol, **eng.status_dict(), "all_time": summarize(j.all_trades())})

    # warm up on today's history without trading it
    warm = list(feed.history_today())
    cut = cfg.max_trades_per_day
    cfg.max_trades_per_day = 0
    for b in warm:
        eng.on_bar(b)
    cfg.max_trades_per_day = cut
    if warm:
        print(f"Warmed up through {warm[-1].ts:%Y-%m-%d %H:%M} ET", flush=True)
    status()
    try:
        for bar in feed.stream():
            eng.on_bar(bar)
            status()
    except KeyboardInterrupt:
        print("\nstopped")


def cmd_funnel(a, cfg):
    """Where do setups die? Counts every engine event (incl. skip reasons)."""
    from collections import Counter
    ev, why = Counter(), Counter()
    def on(k, d):
        ev[k] += 1
        if k == "skip":
            why[d["why"].split(" ")[0] if d["why"].startswith(("risk", "target")) else d["why"]] += 1
    eng = make_engine(cfg, on)
    sweep = isinstance(eng, SweepEngine)
    for b, o in _paired(a.csv, a.csv2, a.tz, a.start, a.end):
        eng.on_bar(b, o) if sweep else eng.on_bar(b)
    for k, v in ev.most_common():
        print(f"  {k:<18} {v}")
    print("  skip reasons:")
    for k, v in why.most_common():
        print(f"    {k:<30} {v}")


def cmd_stats(a, cfg):
    print_summary(summarize(Journal(cfg.data_dir, "paper").all_trades()))


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--config", default="config.yaml")
    sub = ap.add_subparsers(dest="cmd", required=True)
    for name in ("backtest", "sweep", "funnel"):
        p = sub.add_parser(name)
        p.add_argument("--csv", required=True)
        p.add_argument("--csv2", help="companion instrument for SMT (e.g. ES when trading NQ)")
        p.add_argument("--tz", default="UTC", help="tz of naive CSV timestamps (e.g. America/New_York)")
        p.add_argument("--from", dest="start")
        p.add_argument("--to", dest="end")
    sub.add_parser("paper")
    sub.add_parser("stats")
    a = ap.parse_args(argv)
    cfg = load_cfg(a.config)
    {"backtest": cmd_backtest, "sweep": cmd_sweep, "funnel": cmd_funnel, "paper": cmd_paper, "stats": cmd_stats}[a.cmd](a, cfg)


if __name__ == "__main__":
    main()
