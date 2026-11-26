"""Factor registry and the pure functions that turn raw data into factor values.

To add a factor:
  1. Add a FactorDef to REGISTRY (name, direction, description).
  2. Compute it in one of the compute_* functions (or a new provider).
  3. Reference it under a pillar in weights/swing.yaml.
"""
from __future__ import annotations

import re
from dataclasses import dataclass

import warnings

import numpy as np
import pandas as pd


@dataclass(frozen=True)
class FactorDef:
    name: str
    higher_is_better: bool
    description: str
    source: str


REGISTRY: dict[str, FactorDef] = {f.name: f for f in [
    # momentum / technical (yfinance prices)
    FactorDef("ret_1m", True, "1-month (21d) price return", "prices"),
    FactorDef("ret_3m", True, "3-month (63d) price return", "prices"),
    FactorDef("rs_vs_spy", True, "3-month return minus SPY 3-month return", "prices"),
    FactorDef("mom_12_1", True, "12-month return skipping the latest month (t-252 to t-21): classic momentum", "prices"),
    FactorDef("above_50_200dma", True, "Trend: price>50d, price>200d, 50d>200d (0–3)", "prices"),
    FactorDef("rsi_14", True, "14-day RSI (Wilder) — raw, kept for experiments", "prices"),
    FactorDef("rsi_out_of_zone", False,
              "How far RSI sits outside the 50–75 sweet spot (0 = inside)", "prices"),
    FactorDef("extension_50dma", False, "% above the 50-day average (stretched = worse)", "prices"),
    # swing setups (price-only, so they backfill) — stored for filters/research, weight 0 by default
    FactorDef("high_52w_pct", True, "Price as a fraction of its 52-week high (1.0 = at the high)", "prices"),
    FactorDef("ret_5d", False, "5-day return (low = short-term pullback)", "prices"),
    FactorDef("vol_contraction", False, "10-day volatility / 60-day volatility (low = tight, VCP-like)", "prices"),
    FactorDef("volume_surge", True, "Today's volume / 50-day average volume", "prices"),
    # O'Neil / CAN SLIM price factors (How to Make Money in Stocks, ch. 3–5, 15)
    FactorDef("rs_rating", True, "Relative strength 1–99 vs the whole universe (IBD-style: 40% last 3 months, 20% each prior quarter)", "prices"),
    FactorDef("pivot_dist", True, "Close vs the 52-week closing high it's basing under (0 = at the pivot, +0.05 = 5% past it)", "prices"),
    FactorDef("base_weeks", True, "Weeks since that high — length of the current base", "prices"),
    FactorDef("base_depth", False, "Deepest pullback inside the current base (0.25 = corrected 25%)", "prices"),
    FactorDef("prior_uptrend", True, "Advance into the base: base high vs the lowest close in the 6 months before it", "prices"),
    FactorDef("ud_vol_ratio", True, "Up-day volume ÷ down-day volume, last 50 days (> 1 = accumulation)", "prices"),
    FactorDef("ext_200dma", False, "% above the 200-day average (O'Neil: 70–100% above is a sell zone)", "prices"),
    # risk (yfinance prices)
    FactorDef("volatility_60d", False, "Annualized 60-day volatility", "prices"),
    FactorDef("max_drawdown_90d", False, "Worst peak-to-trough drop in last 90 days", "prices"),
    # fundamentals (yfinance info)
    FactorDef("roe", True, "Return on equity", "fundamentals"),
    FactorDef("gross_margin", True, "Gross margin", "fundamentals"),
    FactorDef("operating_margin", True, "Operating margin", "fundamentals"),
    FactorDef("rev_growth_yoy", True, "Revenue growth, year over year", "fundamentals"),
    FactorDef("eps_growth_yoy", True, "Earnings growth, year over year", "fundamentals"),
    FactorDef("fcf_yield", True, "Free cash flow / market cap", "fundamentals"),
    FactorDef("ev_ebitda", False, "Enterprise value / EBITDA (negative EBITDA = no data)", "fundamentals"),
    FactorDef("inst_ownership", True, "% of shares held by institutions", "fundamentals"),
    # revisions (yfinance analyst data)
    FactorDef("eps_est_change_30d", True, "Change in current-year EPS estimate vs 30 days ago", "revisions"),
    FactorDef("earnings_surprise", True, "Latest quarterly EPS surprise % (blank once > ~1 quarter old)", "revisions"),
    FactorDef("days_since_earnings", False, "Trading days since the last earnings report (0 = tonight)", "earnings"),
    FactorDef("eps_q_yoy", True, "Latest quarter's EPS vs the same quarter a year earlier (CAN SLIM 'C')", "earnings"),
    FactorDef("eps_q_yoy_prev", True, "The quarter before that, vs its year-earlier quarter", "earnings"),
    FactorDef("eps_accel", True, "Change in quarterly EPS growth rate (latest minus prior) — acceleration", "earnings"),
    FactorDef("eps_ttm_yoy", True, "Trailing-12-month EPS vs a year earlier (CAN SLIM 'A' proxy)", "earnings"),
    # pre-earnings expectations (swingrank/expect.py) — only for stocks reporting within ~14 days
    FactorDef("pre_crowd", True, "What news / StockTwits / Reddit / X expect from the upcoming report (−1 miss … +1 beat)", "expect"),
    FactorDef("pre_est_rev_7d", True, "Change in the current-quarter EPS estimate over the last 7 days, before the report", "expect"),
    FactorDef("pre_beat_rate", True, "Share of the last 8 reports that beat estimates", "expect"),
    FactorDef("pre_analyst_14d", True, "Analyst upgrades + target raises − downgrades + cuts, last 14 days before the report", "expect"),
    FactorDef("pre_move_ratio", False, "Move options price in for the report ÷ the stock's usual earnings move", "expect"),
    FactorDef("days_to_earnings", True, "Business days until the next scheduled earnings report (info / exit rule, not scored)", "earnings"),
    FactorDef("analyst_net_30d", True, "Analyst upgrades + price-target raises minus downgrades + cuts, last 30 days", "analyst"),
    # smart money (OpenInsider)
    FactorDef("insider_cluster_30d", True, "Distinct insiders buying in last 30 days", "insider"),
    FactorDef("insider_net_buy_usd", True, "Insider $ bought minus $ sold, last 30 days", "insider"),
    # congress (Disclosed Capitol) — windowed by DISCLOSURE date, not trade date
    FactorDef("congress_net_buyers_30d", True,
              "Members of Congress buying minus selling, disclosed in last 30 days", "congress"),
    FactorDef("congress_net_buy_usd_30d", True,
              "Congress $ bought minus sold (range midpoints), disclosed in last 30 days", "congress"),
    FactorDef("congress_leader_net_buyers_30d", True,
              "Same as net buyers, but only members on the congress_leaders list", "congress"),
    # elite traders on X
    FactorDef("elite_mentions_7d", True,
              "Tracked traders (x_accounts.yaml) who posted the $cashtag in last 7 days", "x"),
    # sentiment
    FactorDef("reddit_buzz_chg", True, "Reddit mentions vs 24h ago, log ratio (ApeWisdom)", "reddit"),
    FactorDef("news_score_7d", True, "Headline tone, last 7 days (Finnhub, needs key)", "news"),
]}


RSI_ZONE = (50.0, 75.0)   # healthy-trend band for swing entries; changing it needs a rerun


def lower_is_better() -> set[str]:
    return {n for n, f in REGISTRY.items() if not f.higher_is_better}


# ---------------------------------------------------------------- prices

def _rsi(close: pd.DataFrame, n: int = 14) -> pd.Series:
    delta = close.diff()
    gain = delta.clip(lower=0).ewm(alpha=1 / n, adjust=False).mean()
    loss = (-delta.clip(upper=0)).ewm(alpha=1 / n, adjust=False).mean()
    rs = gain / loss.replace(0, np.nan)
    rsi = 100 - 100 / (1 + rs)
    return rsi.iloc[-1].where(loss.iloc[-1] > 0, 100.0)


def compute_price_factors(close: pd.DataFrame, volume: pd.DataFrame,
                          bench: pd.Series) -> pd.DataFrame:
    """close/volume: rows = dates (ascending), cols = tickers. bench = SPY closes."""
    close = close.sort_index().ffill(limit=3)
    volume = volume.reindex_like(close)
    bench = bench.sort_index().ffill().reindex(close.index).ffill()
    last = close.iloc[-1]
    n_obs = close.notna().sum()

    def ret(n):
        if len(close) <= n:
            return pd.Series(np.nan, index=close.columns)
        r = last / close.iloc[-1 - n] - 1
        return r.where(n_obs > n)

    out = pd.DataFrame(index=close.columns)
    out["price"] = last
    out["adv20"] = (close * volume).iloc[-20:].mean()
    out["ret_1m"] = ret(21)
    out["ret_3m"] = ret(63)
    bench_3m = bench.iloc[-1] / bench.iloc[-64] - 1 if len(bench) > 63 else np.nan
    out["rs_vs_spy"] = out["ret_3m"] - bench_3m
    if len(close) > 252:                             # momentum without the last month (which tends to reverse)
        out["mom_12_1"] = (close.iloc[-22] / close.iloc[-253] - 1).where(n_obs > 252)
    else:
        out["mom_12_1"] = np.nan

    ma50 = close.rolling(50).mean().iloc[-1]
    ma200 = close.rolling(200).mean().iloc[-1]
    trend = (last > ma50).astype(float) + (last > ma200).astype(float) + (ma50 > ma200).astype(float)
    out["above_50_200dma"] = trend.where(ma200.notna())

    out["rsi_14"] = _rsi(close).where(n_obs > 30)
    lo, hi = RSI_ZONE
    out["rsi_out_of_zone"] = np.maximum(np.maximum(lo - out["rsi_14"], out["rsi_14"] - hi), 0) \
        .where(out["rsi_14"].notna())
    out["extension_50dma"] = (last / ma50 - 1).where(ma50.notna())
    rets = close.pct_change(fill_method=None).iloc[-60:]
    out["volatility_60d"] = (rets.std() * np.sqrt(252)).where(rets.count() >= 40)
    yr = close.iloc[-252:]
    out["high_52w_pct"] = (last / yr.max()).where(yr.count() >= 200)
    out["ret_5d"] = ret(5)
    out["vol_contraction"] = (rets.iloc[-10:].std() / rets.std()).where(rets.count() >= 40)
    vavg = volume.iloc[-51:-1].mean()
    out["volume_surge"] = (volume.iloc[-1] / vavg).where(vavg > 0)
    w = close.iloc[-90:]
    out["max_drawdown_90d"] = (-(w / w.cummax() - 1).min()).where(w.count() >= 60)
    out = out.join(oneil_price_factors(close, volume))
    out["ext_200dma"] = (last / ma200 - 1).where(ma200.notna())
    return out


BASE_LOOKBACK = 252     # the pivot is the highest close of the prior year
PRIOR_RUN = 126         # look this far before the base high for the prior uptrend


def oneil_price_factors(close: pd.DataFrame, volume: pd.DataFrame) -> pd.DataFrame:
    """RS rating, base/pivot geometry and up/down volume — closes only (no handle detection).

    Base: the highest close in the prior 252 days (yesterday back) is the pivot. Everything
    since that close is 'the base'. Breakout = today's close above the pivot."""
    out = pd.DataFrame(index=close.columns)
    n = len(close)
    last = close.iloc[-1]
    # RS rating: weighted 12-month performance, percentile across today's universe
    if n > 252:
        r = lambda k: last / close.iloc[-1 - k] - 1
        perf = 0.4 * r(63) + 0.2 * r(126) + 0.2 * r(189) + 0.2 * r(252)
        out["rs_rating"] = (perf.rank(pct=True) * 98 + 1).round()
    else:
        out["rs_rating"] = np.nan
    # base geometry
    c = close.to_numpy(dtype=float)
    if n >= 130:
        lb = min(BASE_LOOKBACK, n - 1)
        win = c[n - 1 - lb:n - 1]                                 # prior lb closes, ending yesterday
        valid = np.isfinite(win).sum(axis=0) >= min(lb, 120)
        filled = np.where(np.isfinite(win), win, -np.inf)
        rev = filled[::-1]
        j_rev = np.argmax(rev, axis=0)                            # last occurrence of the high
        j = (lb - 1 - j_rev)                                      # index within win
        hi = filled[j, np.arange(win.shape[1])]
        rows = np.arange(lb)[:, None]
        after = np.where(rows >= j[None, :], win, np.nan)
        after = np.vstack([after, c[-1:]])
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", RuntimeWarning)   # tickers with no data in the window
            lo = np.nanmin(after, axis=0)
        base_days = lb - j                                        # trading days since the high (incl. today)
        jabs = (n - 1 - lb) + j                                   # index of the high within c
        rows_all = np.arange(n)[:, None]
        pre = np.where((rows_all >= (jabs - PRIOR_RUN)[None, :]) & (rows_all <= jabs[None, :]), c, np.nan)
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", RuntimeWarning)
            pre_lo = np.nanmin(pre, axis=0)
        enough_pre = (jabs - PRIOR_RUN) >= 0
        ok = valid & np.isfinite(hi) & (hi > 0)
        out["pivot_dist"] = np.where(ok, c[-1] / hi - 1, np.nan)
        out["base_weeks"] = np.where(ok, base_days / 5.0, np.nan)
        out["base_depth"] = np.where(ok, 1 - lo / hi, np.nan)
        out["prior_uptrend"] = np.where(ok & enough_pre, hi / pre_lo - 1, np.nan)
    else:
        for k in ("pivot_dist", "base_weeks", "base_depth", "prior_uptrend"):
            out[k] = np.nan
    # accumulation: up-day volume / down-day volume, 50 days
    d = close.diff().iloc[-50:]
    v = volume.reindex_like(close).iloc[-50:]
    up, dn = v.where(d > 0).sum(), v.where(d < 0).sum()
    ratio = (up / dn.where(dn > 0)).fillna(5.0).clip(upper=5.0)      # no down days -> capped at 5
    out["ud_vol_ratio"] = ratio.where((d.count() >= 40) & ((up + dn) > 0))
    return out


# ---------------------------------------------------------- fundamentals

def _num(x):
    try:
        x = float(x)
        return x if np.isfinite(x) else np.nan
    except (TypeError, ValueError):
        return np.nan


def compute_fundamental_factors(info: dict) -> dict:
    """info: a yfinance Ticker.info-style dict."""
    mcap = _num(info.get("marketCap"))
    fcf = _num(info.get("freeCashflow"))
    ev_ebitda = _num(info.get("enterpriseToEbitda"))
    return {
        "name": info.get("shortName") or info.get("longName"),
        "sector": info.get("sector"),
        "market_cap": mcap,
        "roe": _num(info.get("returnOnEquity")),
        "gross_margin": _num(info.get("grossMargins")),
        "operating_margin": _num(info.get("operatingMargins")),
        "rev_growth_yoy": _num(info.get("revenueGrowth")),
        "eps_growth_yoy": _num(info.get("earningsGrowth")),
        "fcf_yield": fcf / mcap if mcap and mcap > 0 else np.nan,
        "ev_ebitda": ev_ebitda if ev_ebitda and ev_ebitda > 0 else np.nan,
        "inst_ownership": _num(info.get("heldPercentInstitutions")),
    }


def compute_revision_factors(eps_trend: pd.DataFrame | None,
                             earnings_hist: pd.DataFrame | None) -> dict:
    out = {"eps_est_change_30d": np.nan, "earnings_surprise": np.nan}
    try:
        if eps_trend is not None and len(eps_trend):
            row = eps_trend.loc["0y"] if "0y" in eps_trend.index else eps_trend.iloc[0]
            cur, ago = _num(row.get("current")), _num(row.get("30daysAgo"))
            if np.isfinite(cur) and np.isfinite(ago) and ago != 0:
                out["eps_est_change_30d"] = (cur - ago) / abs(ago)
    except Exception:
        pass
    try:
        if earnings_hist is not None and len(earnings_hist):
            col = "surprisePercent" if "surprisePercent" in earnings_hist.columns else None
            if col:
                s = earnings_hist.sort_index()[col].dropna()
                if len(s):
                    out["earnings_surprise"] = _num(s.iloc[-1])
    except Exception:
        pass
    return out


# --------------------------------------------------------------- insider

def compute_insider_factors(trades: pd.DataFrame, tickers) -> pd.DataFrame:
    """trades: columns ticker, insider, side ('P' or 'S'), value_usd (positive)."""
    out = pd.DataFrame(index=pd.Index(tickers, name="ticker"))
    if trades is None:
        out["insider_cluster_30d"] = np.nan
        out["insider_net_buy_usd"] = np.nan
        return out
    buys = trades[trades.side == "P"]
    sells = trades[trades.side == "S"]
    out["insider_cluster_30d"] = buys.groupby("ticker")["insider"].nunique()
    net = buys.groupby("ticker")["value_usd"].sum().sub(
        sells.groupby("ticker")["value_usd"].sum(), fill_value=0)
    out["insider_net_buy_usd"] = net
    return out.fillna(0.0)   # fetch succeeded: no trades means zero, not unknown


# -------------------------------------------------------------- congress

def _side(trade_type) -> str | None:
    t = str(trade_type or "").strip().lower()
    if t.startswith(("buy", "purchase")):
        return "P"
    if t.startswith(("sell", "sale")):
        return "S"
    return None   # exchanges, exercises, unknown: ignored


def compute_congress_factors(trades: pd.DataFrame | None, tickers,
                             leaders: list[str] | None = None) -> pd.DataFrame:
    """trades: rows already filtered to the disclosure window."""
    cols = ["congress_net_buyers_30d", "congress_net_buy_usd_30d", "congress_leader_net_buyers_30d"]
    out = pd.DataFrame(index=pd.Index(tickers, name="ticker"), columns=cols, dtype=float)
    if trades is None:
        return out                      # source unavailable -> unknown, weight redistributes
    out[:] = 0.0
    if trades.empty:
        return out
    t = trades.copy()
    t["side"] = t["trade_type"].map(_side)
    t = t.dropna(subset=["side", "ticker"])
    t["ticker"] = t["ticker"].astype(str).str.strip().str.upper().str.replace(".", "-", regex=False)
    t["usd"] = (t["amount_low"].astype(float) + t["amount_high"].astype(float)) / 2
    who = "politician_id" if t["politician_id"].notna().any() else "politician_name"

    def net_people(df):
        b = df[df.side == "P"].groupby("ticker")[who].nunique()
        s = df[df.side == "S"].groupby("ticker")[who].nunique()
        return b.sub(s, fill_value=0)

    out["congress_net_buyers_30d"] = net_people(t).reindex(out.index).fillna(0)
    usd = t.assign(signed=t.usd.where(t.side == "P", -t.usd)).groupby("ticker")["signed"].sum()
    out["congress_net_buy_usd_30d"] = usd.reindex(out.index).fillna(0)
    if leaders:
        pat = "|".join(re.escape(n.strip().lower()) for n in leaders if n.strip())
        lt = t[t["politician_name"].astype(str).str.lower().str.contains(pat)] if pat else t.iloc[0:0]
        out["congress_leader_net_buyers_30d"] = net_people(lt).reindex(out.index).fillna(0)
    return out


# ------------------------------------------------------------ X mentions

def compute_x_factors(mentions: pd.DataFrame | None, tickers) -> pd.DataFrame:
    """mentions: author, ticker rows already filtered to the window."""
    out = pd.DataFrame(index=pd.Index(tickers, name="ticker"), columns=["elite_mentions_7d"], dtype=float)
    if mentions is None:
        return out
    n = mentions.dropna(subset=["ticker"]).groupby("ticker")["author"].nunique() if len(mentions) else pd.Series(dtype=float)
    out["elite_mentions_7d"] = n.reindex(out.index).fillna(0).astype(float)
    return out


# ------------------------------------------------------------- sentiment

POS = {"beat", "beats", "surge", "surges", "soar", "soars", "jump", "jumps", "rally", "record",
       "upgrade", "upgraded", "raises", "raised", "strong", "growth", "profit", "wins", "win",
       "outperform", "buy", "bullish", "approval", "approved", "expands", "partnership", "tops"}
NEG = {"miss", "misses", "plunge", "plunges", "fall", "falls", "drop", "drops", "downgrade",
       "downgraded", "cuts", "cut", "weak", "loss", "lawsuit", "probe", "investigation", "recall",
       "bearish", "sell", "underperform", "slump", "warning", "warns", "fraud", "layoffs", "delay"}


def headline_score(headlines: list[str]) -> float:
    if not headlines:
        return np.nan
    total = 0
    for h in headlines:
        words = {w.strip(".,:;!?'\"()").lower() for w in h.split()}
        total += len(words & POS) - len(words & NEG)
    return total / len(headlines)
