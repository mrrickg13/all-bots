"""Survivorship check: how much do backtest results change when the universe is who was
actually in the index on each day, instead of today's members?

Why it matters: backfilled history uses today's ~1,500 index members. Two things leak in:
  * stocks that were later ADDED (often because they had already run up) are present on days
    before they were in the index -> flatters momentum / breakouts;
  * stocks that were later REMOVED (often after collapsing) are missing -> flatters buying
    beaten-down names, because only the ones that recovered are left.

What we can do for free: the S&P 500 has a point-in-time member list (providers/membership.py).
We fetch Yahoo history for removed names where it still exists (demoted / renamed / still
listed); acquired and bankrupt names usually have none, and we count them as the remaining hole.
MidCap 400 / SmallCap 600 have no free history, so they're reported survivor-only, by tier.

The setups are recomputed here straight from bars (no snapshots needed), so removed names get
exactly the same treatment as current ones.
"""
from __future__ import annotations

import json
import logging
import pickle
import warnings
from datetime import datetime, timezone

import numpy as np
import pandas as pd

from . import research, storage
from .config import db_path

log = logging.getLogger(__name__)

SETUPS = [
    ("oversold_deep", "Deep oversold: RSI < 30 and 15%+ below the 50-day"),
    ("laggard_bounce", "Laggard bounce: RS < 30, up 8%+ in 5 days"),
    ("breakout_leader", "Breakout: new 52-week closing high on 1.5× volume, RS ≥ 80"),
    ("rs_leader", "Becomes an RS leader (rating crosses 90)"),
]
UNIVERSES = [
    ("pit500", "S&P 500, point-in-time members"),
    ("surv500", "S&P 500, today's members (survivors)"),
    ("surv400", "MidCap 400, today's members"),
    ("surv600", "SmallCap 600, today's members"),
]


def out_file():
    return db_path().parent / "survivorship.json"


def _extra_bars_file():
    return db_path().parent / "survivorship_bars.pkl"


def _rsi(C: pd.DataFrame, n: int = 14) -> pd.DataFrame:
    d = C.diff()
    g = d.clip(lower=0).ewm(alpha=1 / n, adjust=False).mean()
    l_ = (-d.clip(upper=0)).ewm(alpha=1 / n, adjust=False).mean()
    return 100 - 100 / (1 + g / l_.replace(0, np.nan))


def features(bars: dict[str, pd.DataFrame]) -> dict[str, pd.DataFrame]:
    """Vectorized setup inputs for every ticker and day (same definitions as factors.py)."""
    C = bars["Close"].ffill(limit=3)
    V = bars["Volume"].reindex_like(C)
    ma50 = C.rolling(50, min_periods=50).mean()
    r = lambda k: C / C.shift(k) - 1
    perf = 0.4 * r(63) + 0.2 * r(126) + 0.2 * r(189) + 0.2 * r(252)
    rs = perf.rank(axis=1, pct=True) * 98 + 1
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", RuntimeWarning)
        hi_prior = C.shift(1).rolling(252, min_periods=200).max()
    vavg = V.shift(1).rolling(50, min_periods=40).mean()
    return {"rsi": _rsi(C), "ext50": C / ma50 - 1, "ret5": r(5), "rs": rs,
            "new_high": C > hi_prior, "vsurge": V / vavg}


def setup_masks(f: dict[str, pd.DataFrame]) -> dict[str, pd.DataFrame]:
    first = lambda m: m & ~m.shift(1, fill_value=False)
    return {
        "oversold_deep": first((f["rsi"] < 30) & (f["ext50"] <= -0.15)),
        "laggard_bounce": first((f["rs"] < 30) & (f["ret5"] >= 0.08)),
        "breakout_leader": first(f["new_high"] & (f["vsurge"] >= 1.5) & (f["rs"] >= 80)),
        "rs_leader": first(f["rs"] >= 90),
    }


def masked_ew(bars: dict[str, pd.DataFrame], mask: pd.DataFrame) -> tuple[pd.Series, pd.Series]:
    """Equal-weight index of only the stocks in the universe on each day."""
    C = bars["Close"]
    O = bars["Open"].reindex_like(C)
    m = mask.reindex_like(C).fillna(False)
    ret = C.pct_change(fill_method=None).clip(-0.5, 1.0).where(m.shift(1, fill_value=False))
    close = 100 * (1 + ret.mean(axis=1).fillna(0.0)).cumprod()
    gap = (O / C.shift(1) - 1).clip(-0.5, 1.0).where(m.shift(1, fill_value=False)).mean(axis=1).fillna(0.0)
    return close.shift(1).fillna(100.0) * (1 + gap), close


def _events(masks: dict[str, pd.DataFrame], universe: pd.DataFrame, start, end) -> dict[str, list]:
    out = {}
    for k, m in masks.items():
        hit = (m & universe.reindex_like(m).fillna(False)).loc[start:end]
        s = hit.stack()
        s = s[s]
        out[k] = [(d.strftime("%Y-%m-%d"), t) for d, t in s.index]
    return out


def fetch_missing(tickers: list[str], years: float, refresh: bool) -> dict[str, pd.DataFrame]:
    f = _extra_bars_file()
    if f.exists() and not refresh:
        with open(f, "rb") as fh:
            cached = pickle.load(fh)
        if set(tickers) <= set(cached.get("asked", [])):
            return cached["bars"]
    from .providers import yahoo
    log.info("survivorship: asking Yahoo for %d former members", len(tickers))
    b = yahoo.download_bars(sorted(tickers), period=f"{int(years) + 2}y") if tickers else {}
    with open(f, "wb") as fh:
        pickle.dump({"asked": sorted(tickers), "bars": b}, fh)
    return b


def run(years: float = 2.0, refresh: bool = False) -> dict:
    from .providers import membership, universe
    data_dir = db_path().parent
    con = storage.connect(db_path())
    try:
        bars = storage.load_bars(con)
    finally:
        con.close()
    if bars["Close"].empty or "SPY" not in bars["Close"].columns:
        raise LookupError("no saved bars — run `python -m swingrank backfill` first")
    end = bars["Close"].index.max()
    start = end - pd.Timedelta(days=int(365.25 * years))

    hist = membership.load_history(data_dir, refresh=refresh)
    tiers = universe.load_tiers(data_dir)
    hist_end = hist["date"].max()
    ever = membership.members_between(hist, start, end)
    have = set(bars["Close"].columns)
    missing = sorted(ever - have)
    extra = fetch_missing(missing, years, refresh)
    found = [t for t in missing if extra and t in extra["Close"].columns and extra["Close"][t].notna().sum() > 20]
    if found:
        idx = bars["Close"].index
        bars = {k: pd.concat([bars[k], extra[k][found].reindex(idx)], axis=1) for k in bars}
    no_data = sorted(set(missing) - set(found))

    days = bars["Close"].index
    pit = membership.members_by_day(hist, days)
    cols = bars["Close"].columns
    pit_mask = pd.DataFrame({d: cols.isin(list(pit[d])) for d in days}, index=cols).T
    tier = pd.Series(tiers).reindex(cols)
    surv = {k: pd.DataFrame(np.repeat((tier == k).to_numpy()[None, :], len(days), axis=0), index=days, columns=cols)
            for k in ("sp500", "sp400", "sp600")}
    umasks = {"pit500": pit_mask, "surv500": surv["sp500"], "surv400": surv["sp400"], "surv600": surv["sp600"]}

    # coverage of the point-in-time S&P 500 inside the window
    w = pit_mask.loc[start:end]
    has = bars["Close"].loc[start:end].notna()
    total_member_days = int(sum(len(pit[d]) for d in w.index))
    coverage = {"member_days_total": total_member_days, "member_days_with_data": int((w & has).to_numpy().sum()),
                "former_members": len(missing), "former_found_on_yahoo": len(found),
                "former_no_data": no_data, "membership_through": hist_end.strftime("%Y-%m-%d")}
    coverage["share_with_data"] = coverage["member_days_with_data"] / max(total_member_days, 1)
    log.info("survivorship: %d former members, %d found on Yahoo, %d with no data",
             len(missing), len(found), len(no_data))

    f = features(bars)
    masks = setup_masks(f)
    labels = SETUPS
    results = {}
    for key, label in UNIVERSES:
        um = umasks[key]
        if not um.to_numpy().any():
            continue
        ew = masked_ew(bars, um)
        ev = research.event_study(_events(masks, um, start, end), bars, bench_series=ew, labels=labels)
        results[key] = {"label": label, "events": {e["key"]: {k: e.get(k) for k in ("n", "d10", "d20", "t20", "hit20")}
                                                   for e in ev},
                        "ew_return": float(ew[1].loc[start:end].iloc[-1] / ew[1].loc[start:end].iloc[0] - 1)}
    bias = {}
    if "pit500" in results and "surv500" in results:
        for k, _ in SETUPS:
            a, b = results["pit500"]["events"].get(k, {}), results["surv500"]["events"].get(k, {})
            if a.get("d20") is not None and b.get("d20") is not None:
                bias[k] = b["d20"] - a["d20"]          # how much the survivor list flatters the setup
    out = research._clean({
        "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "window": [start.strftime("%Y-%m-%d"), end.strftime("%Y-%m-%d")],
        "setups": [{"key": k, "label": l} for k, l in SETUPS], "universes": results,
        "coverage": coverage, "bias_20d": bias,
    })
    out_file().write_text(json.dumps(out))
    return out


def load() -> dict | None:
    try:
        return json.loads(out_file().read_text())
    except (OSError, ValueError):
        return None
