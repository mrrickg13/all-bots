"""Factor definitions and computation from daily candles + funding.

To add a factor: add it to DIRECTION (+1 higher is better, -1 lower is better),
compute it in price_factors() (or another function), then give it a weight in weights/crypto.yaml.
"""
import numpy as np
import pandas as pd

DIRECTION = {
    "ret_7d": 1, "ret_30d": 1, "ret_90d": 1, "rs_btc_30d": 1,
    "dist_ema50": 1, "ema20_over_ema50": 1, "above_sma200": 1,
    "wallets_net": 1,
    "funding_7d": -1,
    "vol_7d_vs_30d": 1,
    "volatility_30d": -1, "drawdown_90d": 1,
}


def price_factors(d1: pd.DataFrame, btc: pd.DataFrame, fund: pd.Series) -> pd.DataFrame:
    """One row per day (as of that day's close) of raw factor values for one coin."""
    c, v = d1["c"], d1["v"] * d1["c"]
    f = pd.DataFrame(index=d1.index)
    f["ret_7d"] = c / c.shift(7) - 1
    f["ret_30d"] = c / c.shift(30) - 1
    f["ret_90d"] = c / c.shift(90) - 1
    bc = btc["c"].reindex(d1.index)
    f["rs_btc_30d"] = f["ret_30d"] - (bc / bc.shift(30) - 1)
    ema20, ema50 = c.ewm(span=20, min_periods=20).mean(), c.ewm(span=50, min_periods=50).mean()
    f["dist_ema50"] = c / ema50 - 1
    f["ema20_over_ema50"] = ema20 / ema50 - 1
    sma200 = c.rolling(200, min_periods=200).mean()
    f["above_sma200"] = np.where(sma200.notna(), c / sma200 - 1, np.nan)
    f["vol_7d_vs_30d"] = v.rolling(7).mean() / v.rolling(30).mean()
    lr = np.log(c).diff()
    f["volatility_30d"] = lr.rolling(30).std() * np.sqrt(365)
    f["drawdown_90d"] = c / c.rolling(90).max() - 1
    if len(fund):
        fd = fund.resample("1D").mean()
        fd.index = fd.index.normalize()
        f["funding_7d"] = fd.rolling(7, min_periods=3).mean().reindex(d1.index.normalize()).values
    else:
        f["funding_7d"] = np.nan
    # forward returns for grading (never used in scoring)
    f["fwd_7d"] = c.shift(-7) / c - 1
    f["fwd_14d"] = c.shift(-14) / c - 1
    return f
