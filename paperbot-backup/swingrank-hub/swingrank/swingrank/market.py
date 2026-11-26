"""Market direction — the 'M' in CAN SLIM (How to Make Money in Stocks, ch. 7).

O'Neil reads the index's own price and volume every day instead of forecasting:
  * distribution day: index closes down on higher volume than the day before
    (professional selling). Several of them inside ~5 weeks precede most tops.
  * follow-through day: in a correction, a rally attempt that on day 4 or later
    closes up strongly on higher volume than the day before. That is the signal
    that a new uptrend has started; without one, new buys mostly fail.

Implemented on SPY's daily close and volume (closes, not intraday lows). Every threshold is a
constant below so the lab can be pointed at variants.
"""
from __future__ import annotations

import numpy as np
import pandas as pd

DIST_DROP = -0.002        # close down at least 0.2% ...
DIST_WINDOW = 25          # ... counted over the last 25 sessions
DIST_EXPIRE_GAIN = 0.05   # a distribution day also expires once the index closes 5% above it
PRESSURE_DAYS = 5         # 5+ distribution days: uptrend under pressure
CORRECTION_DAYS = 7       # 7+ distribution days: correction
CORRECTION_DRAWDOWN = 0.08  # or the index closes 8% below its high since the uptrend began
FTD_MIN_DAY = 4           # follow-through on day 4 or later of a rally attempt
FTD_MIN_GAIN = 0.0125     # up at least 1.25% (book: 1% on the Dow in its era)

UPTREND, PRESSURE, CORRECTION = "uptrend", "pressure", "correction"
LABELS = {UPTREND: "Confirmed uptrend", PRESSURE: "Uptrend under pressure", CORRECTION: "Market in correction"}


def market_state(close: pd.Series, volume: pd.Series) -> pd.DataFrame:
    """Per day: state, distribution-day count, follow-through flag, rally-attempt day."""
    close = close.astype(float).dropna()
    volume = volume.reindex(close.index).astype(float)
    c, v = close.to_numpy(), volume.to_numpy()
    n = len(c)
    chg = np.r_[np.nan, c[1:] / c[:-1] - 1]
    vup = np.r_[False, v[1:] > v[:-1]]
    is_dist = (chg <= DIST_DROP) & vup
    ma50 = close.rolling(50, min_periods=50).mean().to_numpy()

    state = np.empty(n, dtype=object)
    dcount = np.zeros(n, dtype=int)
    ftd = np.zeros(n, dtype=bool)
    rday = np.zeros(n, dtype=int)

    cur = UPTREND if n and (np.isnan(ma50[0]) or c[0] >= ma50[0]) else CORRECTION
    peak = c[0] if n else np.nan
    active: list[int] = []            # indices of live distribution days
    low_i = 0                         # rally-attempt anchor (lowest close of the correction)
    attempt = 0                       # rally-attempt day number (0 = none)
    for i in range(n):
        # expire distribution days: age or a 5% rally above them
        active = [k for k in active if i - k < DIST_WINDOW and c[i] < c[k] * (1 + DIST_EXPIRE_GAIN)]
        if is_dist[i]:
            active.append(i)
        if cur in (UPTREND, PRESSURE):
            peak = max(peak, c[i])
            if len(active) >= CORRECTION_DAYS or c[i] <= peak * (1 - CORRECTION_DRAWDOWN):
                cur, low_i, attempt = CORRECTION, i, 0
            else:
                cur = PRESSURE if len(active) >= PRESSURE_DAYS else UPTREND
        else:
            if c[i] < c[low_i]:                     # new low: any attempt resets
                low_i, attempt = i, 0
            elif attempt == 0 and i > 0 and chg[i] > 0:
                attempt = 1                         # day 1: first up close off the low
            elif attempt > 0:
                attempt += 1
            if attempt >= FTD_MIN_DAY and chg[i] >= FTD_MIN_GAIN and vup[i]:
                ftd[i] = True
                cur, peak, attempt = UPTREND, c[i], 0
                active = []                         # a follow-through resets the count
        state[i] = cur
        dcount[i] = len(active)
        rday[i] = attempt
    return pd.DataFrame({"state": state, "dist_days": dcount, "ftd": ftd, "rally_day": rday},
                        index=close.index)


def risk_on(close: pd.Series, volume: pd.Series, allow_pressure: bool = True) -> pd.Series:
    st = market_state(close, volume)["state"]
    ok = st.eq(UPTREND) | (st.eq(PRESSURE) if allow_pressure else False)
    return ok


def describe(row) -> str:
    if row is None:
        return "market status unknown"
    s = LABELS.get(row["state"], str(row["state"]))
    extra = f" · {int(row['dist_days'])} distribution days"
    if row.get("ftd"):
        extra += " · follow-through day today"
    elif row["state"] == CORRECTION and row.get("rally_day"):
        extra += f" · rally attempt day {int(row['rally_day'])}"
    return s + extra


def latest(con=None) -> dict | None:
    """Current market status from saved SPY bars (None if not enough history)."""
    from . import storage
    from .config import db_path
    own = con is None
    con = con or storage.connect(db_path())
    try:
        start = (pd.Timestamp.today() - pd.Timedelta(days=500)).strftime("%Y-%m-%d")
        b = pd.read_sql("SELECT date, close, volume FROM bars WHERE ticker='SPY' AND date >= ? ORDER BY date",
                        con, params=(start,))
    except Exception:
        return None
    finally:
        if own:
            con.close()
    if len(b) < 60:
        return None
    b.index = pd.to_datetime(b.pop("date"))
    ms = market_state(b["close"], b["volume"])
    if ms.empty:
        return None
    r = ms.iloc[-1].to_dict()
    r["asof"] = ms.index[-1].strftime("%Y-%m-%d")
    r["text"] = describe(r)
    return r
