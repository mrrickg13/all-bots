"""Synthetic market for testing the whole pipeline offline (`swingrank run --demo`)."""
from __future__ import annotations

import numpy as np
import pandas as pd

SECTORS = ["Technology", "Healthcare", "Financial Services", "Consumer Cyclical", "Industrials",
           "Energy", "Communication Services", "Consumer Defensive", "Utilities", "Real Estate",
           "Basic Materials"]


def generate_bars(n: int = 120, days: int = 560, seed: int = 3) -> dict[str, pd.DataFrame]:
    """Synthetic OHLCV with persistent drifts (so momentum genuinely predicts), plus SPY."""
    rng = np.random.default_rng(seed)
    idx = pd.bdate_range(end=pd.Timestamp.today().normalize(), periods=days)
    tickers = [f"T{i:03d}" for i in range(n)]
    drift = np.zeros((days, n))
    d = rng.normal(0, 0.0015, n)
    for t in range(days):                       # slowly wandering drift -> trends persist
        d = 0.995 * d + rng.normal(0, 0.00012, n)
        drift[t] = d
    mkt = rng.normal(0.0004, 0.009, days)
    vol = rng.uniform(0.012, 0.03, n)
    ret = drift + mkt[:, None] + rng.normal(0, 1, (days, n)) * vol
    close = 50 * np.exp(np.cumsum(ret, axis=0))
    gap = rng.normal(0, 0.004, (days, n))
    open_ = np.vstack([close[:1], close[:-1]]) * np.exp(gap)
    hi = np.maximum(open_, close) * (1 + np.abs(rng.normal(0, 0.008, (days, n))))
    lo = np.minimum(open_, close) * (1 - np.abs(rng.normal(0, 0.008, (days, n))))
    volu = rng.lognormal(14, 0.4, (days, n))
    spy = 400 * np.exp(np.cumsum(mkt))
    spy_o = np.concatenate([[spy[0]], spy[:-1]]) * np.exp(rng.normal(0, 0.002, days))
    def frame(a, s):
        f = pd.DataFrame(a, index=idx, columns=tickers)
        f["SPY"] = s
        return f
    return {"Open": frame(open_, spy_o), "High": frame(hi, np.maximum(spy, spy_o) * 1.003),
            "Low": frame(lo, np.minimum(spy, spy_o) * 0.997), "Close": frame(close, spy),
            "Volume": frame(volu, np.full(days, 8e7))}


def x_mentions(tickers: list[str], seed: int = 5) -> pd.DataFrame:
    rng = np.random.default_rng(seed)
    n = 60
    return pd.DataFrame({"author": rng.choice([f"trader{i}" for i in range(12)], n),
                         "ticker": rng.choice(tickers[:40], n)})


def congress_trades(tickers: list[str], seed: int = 11) -> pd.DataFrame:
    rng = np.random.default_rng(seed)
    n = 80
    lo = rng.choice([1001, 15001, 50001, 100001], n)
    return pd.DataFrame({
        "id": np.arange(n), "politician_id": rng.integers(1, 30, n),
        "politician_name": [f"Member {i}" for i in rng.integers(1, 30, n)],
        "ticker": rng.choice(tickers, n), "trade_type": rng.choice(["Buy", "Sell"], n, p=[0.55, 0.45]),
        "amount_low": lo, "amount_high": lo * 3,
    })


def generate(n: int = 160, days: int = 300, seed: int = 7):
    rng = np.random.default_rng(seed)
    idx = pd.bdate_range(end=pd.Timestamp.today().normalize(), periods=days)
    tickers = sorted({"".join(rng.choice(list("ABCDEFGHIJKLMNOPRSTUVWXYZ"), size=rng.integers(2, 5)))
                      for _ in range(n * 2)})[:n]

    drift = rng.normal(0.0004, 0.0012, n)
    vol = rng.uniform(0.012, 0.04, n)
    shocks = rng.normal(drift, vol, size=(days, n))
    start = rng.uniform(8, 400, n)
    close = pd.DataFrame(start * np.exp(np.cumsum(shocks, axis=0)), index=idx, columns=tickers)
    shares = rng.lognormal(17, 1.0, n)
    volume = pd.DataFrame(rng.lognormal(np.log(shares / 300), 0.3, size=(days, n)),
                          index=idx, columns=tickers)
    bench = pd.Series(450 * np.exp(np.cumsum(rng.normal(0.0004, 0.01, days))), index=idx)

    sector = rng.choice(SECTORS, n)
    def maybe(x, p=0.08):
        x = np.asarray(x, dtype=float)
        x[rng.random(len(x)) < p] = np.nan
        return x
    mcap = close.iloc[-1].values * shares
    fund = pd.DataFrame({
        "name": [f"{t} Corp" for t in tickers], "sector": sector, "market_cap": mcap,
        "roe": maybe(rng.normal(0.14, 0.12, n)),
        "gross_margin": maybe(rng.uniform(0.15, 0.8, n)),
        "operating_margin": maybe(rng.normal(0.15, 0.1, n)),
        "rev_growth_yoy": maybe(rng.normal(0.08, 0.15, n)),
        "eps_growth_yoy": maybe(rng.normal(0.1, 0.3, n), 0.15),
        "fcf_yield": maybe(rng.normal(0.04, 0.04, n)),
        "ev_ebitda": maybe(np.where(rng.random(n) < 0.1, np.nan, rng.lognormal(2.6, 0.5, n))),
        "inst_ownership": maybe(rng.uniform(0.3, 0.95, n)),
        "eps_est_change_30d": maybe(rng.normal(0.0, 0.04, n), 0.2),
        "earnings_surprise": maybe(rng.normal(0.03, 0.08, n), 0.1),
    }, index=tickers)

    buyers = rng.choice(tickers, 25)
    trades = pd.DataFrame({
        "ticker": np.concatenate([buyers, rng.choice(tickers, 60)]),
        "insider": [f"Insider {i}" for i in rng.integers(0, 40, 85)],
        "side": ["P"] * 25 + ["S"] * 60,
        "value_usd": rng.lognormal(12, 1.2, 85),
    })
    reddit = pd.Series(rng.normal(0, 0.6, 50), index=rng.choice(tickers, 50, replace=False))
    news = pd.Series(maybe(rng.normal(0.1, 0.4, n), 0.3), index=tickers)
    return close, volume, bench, fund, trades, reddit, news
