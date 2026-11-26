"""Price-only history so timing and momentum research has results immediately.

Rebuilds the price factors (momentum, RSI zone, extension, volatility, drawdown) for every
trading day in the lookback, using only data available on that day. Fundamentals, insider,
congress and X are NOT rebuilt: we don't have point-in-time copies, and faking them would
leak the future into the backtest.

Caveat: the universe is today's index members, so delisted/dropped losers are missing
(survivorship bias). Momentum results from this era read somewhat optimistic.
"""
from __future__ import annotations

import logging

import pandas as pd

from . import storage
from .config import db_path
from .factors import REGISTRY, compute_price_factors

log = logging.getLogger(__name__)

PRICE_FACTORS = sorted(f for f, d in REGISTRY.items() if d.source == "prices")
WINDOW = 260          # rows of history each day's factors need (200dma + slack)


def build_history(bars: dict[str, pd.DataFrame], bench: str = "SPY",
                  skip_dates: set[str] | None = None, every: int = 1, start=None) -> pd.DataFrame:
    """Wide frame: asof, ticker, price, adv20, <price factors>."""
    close, volume = bars["Close"], bars["Volume"]
    spy = close[bench]
    close = close.drop(columns=[bench])
    volume = volume.drop(columns=[bench], errors="ignore")
    skip = skip_dates or set()
    out = []
    idx = close.index
    for i in range(WINDOW, len(idx), every):
        if start is not None and idx[i] < start:
            continue                                   # before the requested lookback: don't build it
        asof = idx[i].strftime("%Y-%m-%d")
        if asof in skip:
            continue
        w = slice(i - WINDOW + 1, i + 1)
        pf = compute_price_factors(close.iloc[w], volume.iloc[w], spy.iloc[w])
        pf = pf[pf["price"].notna()]
        pf.insert(0, "asof", asof)
        out.append(pf.reindex(columns=["asof", "price", "adv20", *PRICE_FACTORS]))
        if len(out) % 50 == 0:
            log.info("backfill: %d days built (at %s)", len(out), asof)
    if not out:
        return pd.DataFrame()
    df = pd.concat(out)
    df.index.name = "ticker"
    return df.reset_index()


def run(years: float = 2.0, limit: int | None = None, from_db: bool = False) -> int:
    """from_db=True rebuilds the history from bars already saved (no download) — use it after
    new price factors are added."""
    from .providers import yahoo
    con = storage.connect(db_path())
    dates = storage.run_dates(con)
    if dates:
        _, meta = storage.load_snapshot(con, dates[0])
        tickers = sorted(meta.index)
    elif from_db:
        tickers = sorted(c for c in storage.load_bars(con)["Close"].columns if c != "SPY")
    else:
        from .providers.universe import load_universe
        tickers = load_universe(db_path().parent)
    if limit:
        tickers = tickers[:limit]
    if from_db:
        bars = storage.load_bars(con)
        if bars["Close"].empty or "SPY" not in bars["Close"].columns:
            raise LookupError("no saved bars — run a normal backfill first")
        keep = [t for t in bars["Close"].columns if t in set(tickers) | {"SPY"}]
        bars = {k: v.reindex(columns=keep) for k, v in bars.items()}
        log.info("backfill: rebuilding from %d saved days x %d tickers", len(bars["Close"]), len(keep))
    else:
        period = f"{int(years) + 2}y"           # extra year so day one has a full 200-day window
        log.info("backfill: downloading %s of daily bars for %d tickers + SPY", period, len(tickers))
        bars = yahoo.download_bars(sorted(set(tickers) | {"SPY"}), period=period)
        n = storage.save_bars(con, bars)
        log.info("backfill: saved %d bars", n)

    cutoff = bars["Close"].index.max() - pd.DateOffset(years=years)
    hist = build_history(bars, skip_dates=set(dates), start=cutoff)
    hist = hist[pd.to_datetime(hist["asof"]) >= cutoff]
    with con:
        con.execute("DROP TABLE IF EXISTS hist_factors")
    hist.to_sql("hist_factors", con, index=False)
    con.execute("CREATE INDEX IF NOT EXISTS ix_hist_asof ON hist_factors (asof)")
    con.commit()
    con.close()
    log.info("backfill: %d trading days of price-only history (%s to %s)",
             hist["asof"].nunique(), hist["asof"].min(), hist["asof"].max())
    return int(hist["asof"].nunique())
