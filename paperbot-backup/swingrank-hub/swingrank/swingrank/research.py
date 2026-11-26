"""Grades the ranking against what prices actually did, and studies entry/exit timing.

Everything here uses the realistic fill: a signal on day D is entered at day D+1's OPEN,
and returns are measured as excess vs SPY over the same window.

Outputs data/research.json, which the Tracker and Research pages read.
"""
from __future__ import annotations

import hashlib
import json
import logging
import math
import pickle
import warnings
from datetime import datetime, timezone

import numpy as np
import pandas as pd

from . import paper, signals, storage
from .config import db_path, load_profile
from .factors import REGISTRY, lower_is_better
from .scoring import score

log = logging.getLogger(__name__)

HORIZONS = (5, 10, 20)
PATH_DAYS = 30
EVENTS = [
    ("enter_top10", "Enters top 10"),
    ("enter_top25", "Enters top 25"),
    ("signals_2plus", "Reaches 2+ signals"),
    ("badge_M", "Becomes a momentum leader (M)"),
    ("badge_R", "Estimates start rising (R)"),
    ("badge_I", "Insider buying appears (I)"),
    ("badge_X", "Elite trader posts it (X)"),
    ("badge_C", "Congress net buying appears (C)"),
    ("enter_top10_bull", "Enters top 10 while SPY > 200-day"),
    ("enter_top10_bear", "Enters top 10 while SPY < 200-day"),
]


def _g(t: pd.DataFrame, col: str) -> pd.Series:
    return t[col].astype(float) if col in t.columns else pd.Series(np.nan, index=t.index)


def _breakout(t: pd.DataFrame) -> pd.Series:
    """O'Neil's buy point: new high off a sound base, on volume, by a leader. Not more than
    5% past the pivot (he never chases further)."""
    return ((_g(t, "pivot_dist") >= 0) & (_g(t, "pivot_dist") <= 0.05) & (_g(t, "base_weeks") >= 6)
            & (_g(t, "base_depth") <= 0.35) & (_g(t, "prior_uptrend") >= 0.30)
            & (_g(t, "rs_rating") >= 80) & (_g(t, "volume_surge") >= 1.5))


# Classic swing setups, testable on price-only history. Each fires on the FIRST day it's true.
SETUPS = [
    ("pullback_leader", "Leader pulls back: top 25, full uptrend, 5-day dip ≥ 3%",
     lambda t: (_g(t, "rank") <= 25) & (_g(t, "above_50_200dma") >= 3) & (_g(t, "ret_5d") <= -0.03)),
    ("tight_near_high", "Tight near the high: top 50, 10d/60d volatility ≤ 0.6, within 5% of 52-week high",
     lambda t: (_g(t, "rank") <= 50) & (_g(t, "vol_contraction") <= 0.6) & (_g(t, "high_52w_pct") >= 0.95)),
    ("volume_breakout", "Volume breakout: new 52-week high on ≥ 1.8× average volume (top 100)",
     lambda t: (_g(t, "rank") <= 100) & (_g(t, "high_52w_pct") >= 0.995) & (_g(t, "volume_surge") >= 1.8)),
    ("leader_not_extended", "Leader, not extended: top 25 and < 8% above the 50-day",
     lambda t: (_g(t, "rank") <= 25) & (_g(t, "extension_50dma") < 0.08) & (_g(t, "extension_50dma") > 0)),
    ("extended_leader", "Extended leader: top 25 and ≥ 20% above the 50-day (chase test)",
     lambda t: (_g(t, "rank") <= 25) & (_g(t, "extension_50dma") >= 0.20)),
    ("overbought_leader", "Overbought leader: top 25 and RSI ≥ 80 (chase test)",
     lambda t: (_g(t, "rank") <= 25) & (_g(t, "rsi_14") >= 80)),
    # earnings (post-earnings drift) — fire on the evening the report becomes known
    ("earnings_beat", "Earnings beat ≥ 5% (any stock)",
     lambda t: (_g(t, "days_since_earnings") == 0) & (_g(t, "earnings_surprise") >= 0.05)),
    ("earnings_big_beat", "Earnings beat ≥ 15% (any stock)",
     lambda t: (_g(t, "days_since_earnings") == 0) & (_g(t, "earnings_surprise") >= 0.15)),
    ("earnings_beat_leader", "Earnings beat ≥ 5% by a top-100 stock",
     lambda t: (_g(t, "days_since_earnings") == 0) & (_g(t, "earnings_surprise") >= 0.05) & (_g(t, "rank") <= 100)),
    ("earnings_miss", "Earnings miss ≤ −5% (contrast)",
     lambda t: (_g(t, "days_since_earnings") == 0) & (_g(t, "earnings_surprise") <= -0.05)),
    # insider buying
    ("insider_cluster", "Insider cluster: 2+ insiders buying within 30 days",
     lambda t: _g(t, "insider_cluster_30d") >= 2),
    ("insider_cluster_3", "Strong insider cluster: 3+ insiders buying",
     lambda t: _g(t, "insider_cluster_30d") >= 3),
    ("insider_leader", "Insider buying in a top-100 stock",
     lambda t: (_g(t, "insider_cluster_30d") >= 1) & (_g(t, "rank") <= 100)),
    ("insider_net_seller", "Heavy net insider selling (contrast)",
     lambda t: _g(t, "insider_net_buy_usd") <= -5_000_000),
    # mean reversion
    ("oversold_deep", "Deep oversold: RSI < 30 and 15%+ below the 50-day",
     lambda t: (_g(t, "rsi_14") < 30) & (_g(t, "extension_50dma") <= -0.15)),
    ("reversal_day", "Reversal: still below the 50-day, +8% in 5 days on 2× volume",
     lambda t: (_g(t, "extension_50dma") <= -0.03) & (_g(t, "ret_5d") >= 0.08) & (_g(t, "volume_surge") >= 2.0)),
    ("oversold_no_earnings", "Deep oversold with no earnings in the next 10 days",
     lambda t: (_g(t, "rsi_14") < 30) & (_g(t, "extension_50dma") <= -0.15) & ~(_g(t, "days_to_earnings") <= 10)),
    # analyst actions (Yahoo upgrades/downgrades, dated)
    ("analyst_upgrades", "Analysts turning up: net 2+ upgrades / target raises in 30 days",
     lambda t: _g(t, "analyst_net_30d") >= 2),
    ("analyst_upgrades_leader", "Analysts turning up on a top-100 stock",
     lambda t: (_g(t, "analyst_net_30d") >= 2) & (_g(t, "rank") <= 100)),
    ("analyst_downgrades", "Analysts turning down: net 2+ downgrades / cuts (contrast)",
     lambda t: _g(t, "analyst_net_30d") <= -2),
    # O'Neil / CAN SLIM (How to Make Money in Stocks)
    ("base_breakout", "N+L+S: close 0–5% past a 6-week+ base high (≤ 35% deep, 30%+ prior run), RS ≥ 80, volume ≥ 1.5×",
     lambda t: _breakout(t)),
    ("canslim_breakout", "CAN SLIM: base breakout above + latest quarter EPS ≥ +25% YoY",
     lambda t: _breakout(t) & (_g(t, "eps_q_yoy") >= 0.25)),
    ("eps_accelerating", "C: two quarters of EPS ≥ +25% YoY and accelerating (fires on the report)",
     lambda t: (_g(t, "days_since_earnings") == 0) & (_g(t, "eps_q_yoy") >= 0.25)
     & (_g(t, "eps_q_yoy_prev") >= 0.25) & (_g(t, "eps_accel") > 0)),
    ("rs_laggard_bounce", "Contrast (book: avoid laggards): RS < 30 stock up 8%+ in 5 days",
     lambda t: (_g(t, "rs_rating") < 30) & (_g(t, "ret_5d") >= 0.08)),
    # earnings calendar
    ("pre_earnings_leader", "Top-25 stock a week before earnings (run-up test)",
     lambda t: (_g(t, "rank") <= 25) & (_g(t, "days_to_earnings") == 5)),
]
EVENTS += [(k, label) for k, label, _ in SETUPS]


def equal_weight(bars: dict[str, pd.DataFrame], exclude=("SPY",)) -> tuple[pd.Series, pd.Series]:
    """Equal-weight index of the whole universe (the 'average stock'): open and close levels.
    The fair benchmark for equal-weighted portfolios — SPY is cap-weighted and mega-cap heavy."""
    C = bars["Close"].drop(columns=[c for c in exclude if c in bars["Close"].columns])
    O = bars["Open"].reindex(columns=C.columns)
    r = C.pct_change(fill_method=None).clip(-0.5, 1.0).mean(axis=1).fillna(0.0)
    close = 100 * (1 + r).cumprod()
    gap = (O / C.shift(1) - 1).clip(-0.5, 1.0).mean(axis=1).fillna(0.0)
    opn = close.shift(1).fillna(100.0) * (1 + gap)
    return opn, close


def spy_regime(bars: dict[str, pd.DataFrame], sma: int = 200, bench: str = "SPY") -> dict[str, bool]:
    c = bars["Close"][bench]
    ok = c > c.rolling(sma, min_periods=sma).mean()
    return {d.strftime("%Y-%m-%d"): bool(v) for d, v in ok.items()}


def research_file():
    return db_path().parent / "research.json"


def _cache_file():
    return db_path().parent / "research_scores.pkl"


# ------------------------------------------------------------------ panel

def load_panel(con) -> tuple[pd.DataFrame, pd.DataFrame, dict]:
    """raw factors and meta, MultiIndex (asof, ticker); plus era info.
    era["live_dates"] lists dates with full (live) snapshots; it is dropped before writing JSON."""
    live_dates = storage.run_dates(con)
    raws, metas = [], []
    for d in sorted(live_dates):
        r, m = storage.load_snapshot(con, d)
        r.index = pd.MultiIndex.from_product([[d], r.index], names=["asof", "ticker"])
        m.index = pd.MultiIndex.from_product([[d], m.index], names=["asof", "ticker"])
        raws.append(r)
        metas.append(m)
    hist_dates: list[str] = []
    has_hist = con.execute("SELECT 1 FROM sqlite_master WHERE name='hist_factors'").fetchone()
    if has_hist:
        h = pd.read_sql("SELECT * FROM hist_factors", con)
        h = h[~h["asof"].isin(live_dates)]
        if len(h):
            hist_dates = sorted(h["asof"].unique())
            h = h.set_index(["asof", "ticker"])
            latest_meta = metas[-1].droplevel(0) if metas else pd.DataFrame(columns=["name", "sector"])
            hm = h[["price", "adv20"]].copy()
            tick = hm.index.get_level_values("ticker")
            hm["sector"] = latest_meta["sector"].reindex(tick).values if len(latest_meta) else None
            hm["name"] = latest_meta["name"].reindex(tick).values if len(latest_meta) else None
            raws.insert(0, h.drop(columns=["price", "adv20"]))
            metas.insert(0, hm)
    if not raws:
        return pd.DataFrame(), pd.DataFrame(), {}
    raw = pd.concat(raws).sort_index()
    meta = pd.concat(metas).sort_index()
    raw, ev_note = _join_events(con, raw)
    era = {
        "price_only": {"start": hist_dates[0], "end": hist_dates[-1], "days": len(hist_dates)} if hist_dates else None,
        "live": {"start": min(live_dates), "end": max(live_dates), "days": len(live_dates)} if live_dates else None,
        "live_dates": sorted(live_dates),
        "events": ev_note,
    }
    return raw, meta, era


UNIVERSES = {
    "all": "Today's ~1,500 index members (survivor list)",
    "pit500": "S&P 500, members as of each day",
    "sp500": "Today's S&P 500 members (survivor list)",
}


def universe_mode(cfg: dict, override: str | None = None) -> str:
    import os
    m = override or os.environ.get("SWINGRANK_RESEARCH_UNIVERSE") or (cfg.get("universe") or {}).get("research", "all")
    if m not in UNIVERSES:
        raise ValueError(f"universe must be one of {', '.join(UNIVERSES)}")
    return m


def membership_mask(mode: str, days, columns) -> pd.DataFrame | None:
    """days x tickers bool: who is in the research universe on each day (None = everyone)."""
    if mode == "all":
        return None
    from .providers import membership, universe
    data_dir = db_path().parent
    cols = pd.Index(columns)
    days = pd.DatetimeIndex(days)
    if mode == "sp500":
        tiers = universe.load_tiers(data_dir)
        row = cols.isin([t for t, x in tiers.items() if x == "sp500"])
        return pd.DataFrame(np.repeat(row[None, :], len(days), axis=0), index=days, columns=cols)
    hist = membership.load_history(data_dir)
    hist_end = hist["date"].max()
    current = None
    by_day = membership.members_by_day(hist, days)
    rows = []
    for d in days:
        if d > hist_end + pd.Timedelta(days=45):          # history is updated by hand every few months
            if current is None:
                tiers = universe.load_tiers(data_dir)
                current = frozenset(t for t, x in tiers.items() if x == "sp500") | by_day[d]
            rows.append(cols.isin(list(current)))
        else:
            rows.append(cols.isin(list(by_day[d])))
    return pd.DataFrame(np.vstack(rows), index=days, columns=cols)


def restrict(raw: pd.DataFrame, meta: pd.DataFrame, mask: pd.DataFrame | None):
    """Keep only (day, ticker) rows inside the universe that day."""
    if mask is None:
        return raw, meta
    s = mask.stack()
    s.index = s.index.set_names(["asof", "ticker"])
    s.index = s.index.set_levels(s.index.levels[0].strftime("%Y-%m-%d"), level=0)
    keep = s.reindex(raw.index).fillna(False).to_numpy(dtype=bool)
    return raw[keep], meta.reindex(raw.index[keep])


def benchmark(bars: dict[str, pd.DataFrame], mask: pd.DataFrame | None) -> tuple[pd.Series, pd.Series]:
    """Equal-weight 'average stock' of the research universe (open, close levels)."""
    if mask is None:
        return equal_weight(bars)
    from .survivorship import masked_ew
    m = mask.reindex(bars["Close"].index).ffill().reindex(columns=bars["Close"].columns).fillna(False)
    if "SPY" in m.columns:
        m["SPY"] = False
    return masked_ew(bars, m.astype(bool))


def load_universe_panel(con, bars, cfg: dict, override: str | None = None):
    """load_panel + the configured research universe. Returns raw, meta, era, (ew_open, ew_close)."""
    raw, meta, era = load_panel(con)
    mode = universe_mode(cfg, override)
    if raw.empty:
        return raw, meta, era, equal_weight(bars)
    mask = None
    label = UNIVERSES[mode]
    if mode != "all":
        days = pd.DatetimeIndex(sorted(bars["Close"].index))
        tick = sorted(set(raw.index.get_level_values(1)) | set(bars["Close"].columns))
        try:
            mask = membership_mask(mode, days, tick)
            if not mask.to_numpy().any():
                raise ValueError("membership list matched no tickers")
        except Exception as e:
            log.warning("research: %s universe unavailable (%s) — using all tickers", mode, e)
            mask, label, mode = None, UNIVERSES["all"] + f" ({mode} unavailable)", "all"
        if mask is not None:
            raw, meta = restrict(raw, meta, mask)
            log.info("research: universe %s — %d ticker-days kept", mode, len(raw))
    era["universe"] = {"mode": mode, "label": label}
    return raw, meta, era, benchmark(bars, mask)


def _join_events(con, raw: pd.DataFrame) -> tuple[pd.DataFrame, dict]:
    """Fill earnings/insider factors from the point-in-time event tables where the snapshot
    doesn't already have them (i.e. price-only history days)."""
    from .providers import events
    dates = sorted(raw.index.get_level_values(0).unique())
    tickers = sorted(raw.index.get_level_values(1).unique())
    note = {}
    ep = events.earnings_panel(con, dates, tickers)
    if len(ep):
        ep = ep.reindex(raw.index)
        for c in ep.columns:
            raw[c] = raw[c].combine_first(ep[c]) if c in raw.columns else ep[c]
        note["earnings_rows"] = int(ep["days_since_earnings"].notna().sum())
    ip = events.insider_panel(con, dates, tickers)
    if len(ip):
        ip = ip.reindex(raw.index)
        for c in ip.columns:
            raw[c] = raw[c].combine_first(ip[c]) if c in raw.columns else ip[c]
        note["insider_days"] = int(ip.index.get_level_values(0)[ip.iloc[:, 0].notna()].nunique())
    ap = events.analyst_panel(con, dates, tickers)
    if len(ap):
        ap = ap.reindex(raw.index)
        for c in ap.columns:
            raw[c] = raw[c].combine_first(ap[c]) if c in raw.columns else ap[c]
        note["analyst_days"] = int(ap.index.get_level_values(0)[ap.iloc[:, 0].notna()].nunique())
    note["fingerprint"] = events.fingerprint(con)
    return raw, note


def _cfg_key(cfg: dict) -> str:
    keep = {k: cfg.get(k) for k in ("pillars", "factors", "normalize", "min_sector_size", "flip",
                                    "confluence", "universe")}
    return hashlib.sha1(json.dumps(keep, sort_keys=True, default=str).encode()).hexdigest()


def scored_panel(raw: pd.DataFrame, meta: pd.DataFrame, cfg: dict, era: dict) -> dict[str, pd.DataFrame]:
    """asof -> per-ticker rank/total/pillars/signals using the CURRENT weights.
    Price-only dates are cached (they never change unless weights or the backfill change)."""
    rcfg = {**cfg, "universe": {**(cfg.get("universe") or {}), "min_coverage": 0}}
    key = ("v3" + _cfg_key(rcfg) + json.dumps(era.get("price_only"), sort_keys=True)
           + str((era.get("events") or {}).get("fingerprint")) + str((era.get("universe") or {}).get("mode")))
    live = set(era.get("live_dates") or [])
    cache = {}
    try:
        with open(_cache_file(), "rb") as f:
            c = pickle.load(f)
        if c.get("key") == key:
            cache = c.get("frames", {})
    except Exception:
        pass
    out = {}
    dates = raw.index.get_level_values(0).unique()
    for i, d in enumerate(dates):
        if d not in live and d in cache:
            out[d] = cache[d]
            continue
        t, _ = score(raw.loc[d], meta.loc[d], rcfg, explain=False)
        t = t.join(signals.compute(t, raw.loc[d], rcfg))
        keep = ["total", "rank", "signals", "badges", *[c for c in t.columns if c.startswith("pillar_")]]
        rd = raw.loc[d].dropna(axis=1, how="all").astype("float32")   # raw values for filters/setups
        out[d] = t[keep].join(rd)
        if i and i % 100 == 0:
            log.info("research: scored %d/%d days", i, len(dates))
    hist_frames = {d: f for d, f in out.items() if d not in live}
    try:
        with open(_cache_file(), "wb") as f:
            pickle.dump({"key": key, "frames": hist_frames}, f)
    except Exception as e:
        log.warning("research: could not write score cache: %s", e)
    return out


# -------------------------------------------------------- forward returns

def forward_excess(bars: dict[str, pd.DataFrame], horizons=HORIZONS, bench="SPY") -> dict[int, pd.DataFrame]:
    """Excess return vs SPY from next day's open to the close h days after the signal day."""
    O, C = bars["Open"], bars["Close"]
    entry = O.shift(-1)
    out = {}
    for h in horizons:
        r = C.shift(-h) / entry - 1
        out[h] = r.sub(r[bench], axis=0).drop(columns=[bench])
    return out


def _wide(series: pd.Series, dates, cols) -> pd.DataFrame:
    w = series.unstack("ticker")
    w.index = pd.to_datetime(w.index)
    return w.reindex(index=dates, columns=cols)


def _row_ic(X: pd.DataFrame, Y: pd.DataFrame, min_n: int = 30):
    """Per-date Spearman IC and top-minus-bottom quintile spread."""
    m = X.notna() & Y.notna()
    Xm, Ym = X.where(m), Y.where(m)
    n = m.sum(axis=1)
    Xr, Yr = Xm.rank(axis=1), Ym.rank(axis=1)
    xc = Xr.sub(Xr.mean(axis=1), axis=0)
    yc = Yr.sub(Yr.mean(axis=1), axis=0)
    ic = (xc * yc).sum(axis=1) / np.sqrt((xc ** 2).sum(axis=1) * (yc ** 2).sum(axis=1))
    q = Xr.div(n, axis=0)
    spread = Ym.where(q > 0.8).mean(axis=1) - Ym.where(q <= 0.2).mean(axis=1)
    ok = n >= min_n
    return ic.where(ok), spread.where(ok)


def _summ(ic: pd.Series, spread: pd.Series, h: int) -> dict:
    ic = ic.dropna()
    if ic.empty:
        return {"n_days": 0}
    sample = ic.iloc[::h]                        # non-overlapping windows for the t-stat
    t = sample.mean() / sample.std() * math.sqrt(len(sample)) if len(sample) > 2 and sample.std() > 0 else None
    return {"n_days": int(len(ic)), "ic": float(ic.mean()), "ic_ir": float(ic.mean() / ic.std()) if ic.std() > 0 else None,
            "t": None if t is None else float(t), "hit": float((ic > 0).mean()),
            "spread": float(spread.dropna().mean()) if spread.notna().any() else None}


def ic_report(raw, scored, fwd, cfg) -> list[dict]:
    dates = pd.to_datetime(sorted(raw.index.get_level_values(0).unique()))
    cols = fwd[HORIZONS[0]].columns
    lower = lower_is_better() ^ set(cfg.get("flip") or [])
    rows = []
    used = {f: p for p, fs in cfg["factors"].items() for f in (fs or {})}
    for f in sorted(REGISTRY):
        if f not in raw.columns:
            continue
        X = _wide(raw[f] * (-1 if f in lower else 1), dates, cols)
        row = {"name": f, "kind": "factor", "pillar": used.get(f), "weight": (cfg["factors"].get(used.get(f)) or {}).get(f) if used.get(f) else None,
               "source": REGISTRY[f].source}
        for h in HORIZONS:
            row[f"h{h}"] = _summ(*_row_ic(X, fwd[h].reindex(dates)), h)
        rows.append(row)
    sp = pd.concat({d: s for d, s in scored.items()}, names=["asof", "ticker"])
    for c in ["total", *[c for c in sp.columns if c.startswith("pillar_")]]:
        X = _wide(sp[c], dates, cols)
        row = {"name": c, "kind": "score" if c == "total" else "pillar",
               "weight": cfg["pillars"].get(c[7:]) if c != "total" else None}
        for h in HORIZONS:
            row[f"h{h}"] = _summ(*_row_ic(X, fwd[h].reindex(dates)), h)
        rows.append(row)
    return rows


def suggest_weights(ic_rows: list[dict], cfg: dict, min_windows: int = 6) -> dict:
    """Weights proportional to positive IC information ratio at the graded horizon.
    Never applied automatically."""
    h = int(str(cfg.get("grade_against", "fwd_return_20d")).split("_")[-1].rstrip("d") or 20)
    h = h if h in HORIZONS else 20
    by = {r["name"]: r.get(f"h{h}", {}) for r in ic_rows}

    def enough(s):
        return s.get("n_days", 0) // h >= min_windows and s.get("ic_ir") is not None

    out = {"horizon": h, "pillars": {}, "factors": {}, "flags": []}
    pw = cfg["pillars"]
    pills = {p: by.get(f"pillar_{p}", {}) for p in pw}
    good = {p: max(s["ic_ir"], 0) for p, s in pills.items() if enough(s)}
    if good and sum(good.values()) > 0:
        budget = sum(pw[p] for p in good)
        tot = sum(good.values())
        for p in pw:
            out["pillars"][p] = {"current": pw[p], "suggested": round(budget * good[p] / tot, 1) if p in good else None}
    for p, fs in cfg["factors"].items():
        fs = fs or {}
        ok = {f: max(by[f]["ic_ir"], 0) for f in fs if f in by and enough(by[f])}
        budget = sum(fs[f] for f in ok)
        tot = sum(ok.values())
        out["factors"][p] = {f: {"current": w, "suggested": (round(budget * ok[f] / tot, 1) if tot > 0 else w) if f in ok else None}
                             for f, w in fs.items()}
    for name, s in by.items():
        if enough(s) and s.get("t") is not None and s["t"] < -2:
            out["flags"].append(f"{name}: reliably predicts the WRONG way (t={s['t']:.1f}) — consider flip or weight 0")
    return out


# ------------------------------------------------------- market direction

def market_study(bars: dict[str, pd.DataFrame], ew_close: pd.Series, bench: str = "SPY") -> dict:
    """O'Neil's M: how did SPY and the average stock do over the next 20 days, by market state?
    Plus every follow-through day and what followed it."""
    from . import market
    if "Volume" not in bars or bench not in bars["Volume"].columns:
        return {}
    spy = bars["Close"][bench]
    ms = market.market_state(spy, bars["Volume"][bench])
    out = {"current": {**ms.iloc[-1].to_dict(), "asof": ms.index[-1].strftime("%Y-%m-%d"),
                       "text": market.describe(ms.iloc[-1].to_dict())}}
    f_spy = spy.shift(-20) / spy - 1
    ewc = ew_close.reindex(spy.index)
    f_ew = ewc.shift(-20) / ewc - 1
    rows = []
    for st in (market.UPTREND, market.PRESSURE, market.CORRECTION):
        m = ms.state.eq(st) & f_spy.notna()
        sub = np.arange(m.sum()) % 20 == 0                    # non-overlapping sample for the t-stat
        x = f_ew[m].to_numpy()
        xs = x[sub]
        t = float(np.nanmean(xs) / (np.nanstd(xs, ddof=1) / np.sqrt(len(xs)))) if len(xs) > 2 else None
        rows.append({"state": st, "label": market.LABELS[st], "days": int(m.sum()),
                     "spy_20d": float(f_spy[m].mean()) if m.any() else None,
                     "ew_20d": float(np.nanmean(x)) if len(x) else None,
                     "ew_hit": float((x > 0).mean()) if len(x) else None, "t": t})
    out["by_state"] = rows
    ftds = []
    for d in ms.index[ms.ftd]:
        i = spy.index.get_loc(d)
        ftds.append({"date": d.strftime("%Y-%m-%d"),
                     "spy_20d": float(spy.iloc[i + 20] / spy.iloc[i] - 1) if i + 20 < len(spy) else None,
                     "spy_60d": float(spy.iloc[i + 60] / spy.iloc[i] - 1) if i + 60 < len(spy) else None})
    out["follow_through_days"] = ftds
    trans = ms.state.ne(ms.state.shift())
    out["changes"] = [{"date": d.strftime("%Y-%m-%d"), "state": s} for d, s in ms.state[trans].items()][-20:]
    return out


# ------------------------------------------------------------- robustness

ROBUST_KEYS = ["oversold_deep", "oversold_no_earnings", "earnings_big_beat"]
STRESS_DD = 0.10          # SPY 10%+ below its 52-week high = market stress


def event_returns(events: list[tuple[str, str]], bars, ew: tuple[pd.Series, pd.Series], h: int = 20) -> pd.DataFrame:
    """One row per event: date, ticker, excess return over h days (next open -> close h days later)
    vs the equal-weight benchmark, same convention as event_study."""
    O, C = bars["Open"], bars["Close"]
    cols = {c: j for j, c in enumerate(C.columns)}
    pos = {d.strftime("%Y-%m-%d"): i for i, d in enumerate(C.index)}
    On, Cn = O.to_numpy(dtype=float), C.to_numpy(dtype=float)
    BO = ew[0].reindex(C.index).to_numpy(dtype=float)
    BC = ew[1].reindex(C.index).to_numpy(dtype=float)
    rows = []
    for d, t in events:
        i, j = pos.get(d), cols.get(t)
        if i is None or j is None or i + h >= len(C.index):
            continue
        e, eb = On[i + 1, j], BO[i + 1]
        x, xb = Cn[i + h, j], BC[i + h]
        if e > 0 and eb > 0 and np.isfinite(x) and np.isfinite(xb):
            rows.append((d, t, (x / e - 1) - (xb / eb - 1)))
    df = pd.DataFrame(rows, columns=["date", "ticker", "x"])
    df["date"] = pd.to_datetime(df["date"])
    return df


def _t(v: np.ndarray) -> float | None:
    v = v[np.isfinite(v)]
    return float(v.mean() / (v.std(ddof=1) / np.sqrt(len(v)))) if len(v) >= 5 and v.std(ddof=1) > 0 else None


def robustness(events: dict[str, list], bars, ew, keys=ROBUST_KEYS) -> list[dict]:
    """Is an edge spread over time, or one crash-and-rebound episode?
    * by quarter; * calm vs stressed market (SPY 10%+ off its high);
    * without its single busiest month; * t-stat clustered by week (events in the same week
      move together, so counting them as independent overstates certainty)."""
    spy = bars["Close"]["SPY"]
    stress = (spy / spy.rolling(252, min_periods=120).max() - 1 <= -STRESS_DD)
    labels = dict(EVENTS)
    out = []
    for k in keys:
        df = event_returns(events.get(k, []), bars, ew)
        row = {"key": k, "label": labels.get(k, k), "n": int(len(df))}
        if len(df) < 20:
            out.append(row)
            continue
        df["stress"] = stress.reindex(df.date).astype("boolean").fillna(False).to_numpy(dtype=bool)
        df["q"] = df.date.dt.to_period("Q").astype(str)
        df["m"] = df.date.dt.to_period("M").astype(str)
        df["w"] = df.date.dt.to_period("W").astype(str)
        row["mean"] = float(df.x.mean())
        row["t_naive"] = _t(df.x.to_numpy())
        wk = df.groupby("w").x.mean().to_numpy()
        row["t_weekly"] = _t(wk)
        row["weeks"] = int(len(wk))
        row["by_quarter"] = [{"q": q, "n": int(len(g)), "mean": float(g.x.mean()), "hit": float((g.x > 0).mean())}
                             for q, g in df.groupby("q")]
        top_m = df.m.value_counts()
        busiest = top_m.index[0]
        rest = df[df.m != busiest]
        row["busiest_month"] = {"month": busiest, "n": int(top_m.iloc[0]), "share": float(top_m.iloc[0] / len(df)),
                                "mean": float(df[df.m == busiest].x.mean())}
        row["ex_busiest"] = {"n": int(len(rest)), "mean": float(rest.x.mean()) if len(rest) else None,
                             "t_weekly": _t(rest.groupby("w").x.mean().to_numpy())}
        for name, g in (("stress", df[df.stress]), ("calm", df[~df.stress])):
            row[name] = {"n": int(len(g)), "mean": float(g.x.mean()) if len(g) else None,
                         "hit": float((g.x > 0).mean()) if len(g) else None,
                         "t_weekly": _t(g.groupby("w").x.mean().to_numpy()) if len(g) else None}
        q = pd.DataFrame(row["by_quarter"])
        row["quarters_positive"] = f"{int((q['mean'] > 0).sum())}/{len(q)}"
        out.append(row)
    return out


# ---------------------------------------------------------- event studies

def _events(scored: dict[str, pd.DataFrame], regime: dict[str, bool] | None = None) -> dict[str, list[tuple[str, str]]]:
    days = sorted(scored)
    ev = {k: [] for k, _ in EVENTS}
    regime = regime or {}
    prev, prev_setup = None, {}
    for d in days:
        t = scored[d]
        now_setup = {k: fn(t).astype("boolean").fillna(False).astype(bool) for k, _, fn in SETUPS}
        if prev is not None:
            for k, cur in now_setup.items():
                was = prev_setup[k].reindex(t.index).astype("boolean").fillna(False).astype(bool)
                ev[k] += [(d, x) for x in t.index[cur & ~was]]
            pr = prev["rank"].reindex(t.index)
            ps = prev["signals"].reindex(t.index).fillna(0)
            pb = prev["badges"].reindex(t.index).fillna("")
            for k, cut in (("enter_top10", 10), ("enter_top25", 25)):
                hit = (t["rank"] <= cut) & ~(pr <= cut)
                ev[k] += [(d, x) for x in t.index[hit.fillna(False)]]
                if k == "enter_top10" and d in regime:
                    ev["enter_top10_bull" if regime[d] else "enter_top10_bear"] += \
                        [(d, x) for x in t.index[hit.fillna(False)]]
            hit = (t["signals"] >= 2) & (ps < 2)
            ev["signals_2plus"] += [(d, x) for x in t.index[hit]]
            for L in "MRIXC":
                now = t["badges"].str.contains(L, regex=False)
                was = pb.str.contains(L, regex=False)
                ev[f"badge_{L}"] += [(d, x) for x in t.index[now & ~was]]
        prev, prev_setup = t, now_setup
    return ev


def event_study(events, bars, bench="SPY", bench_series: tuple[pd.Series, pd.Series] | None = None,
                labels: list[tuple[str, str]] | None = None) -> list[dict]:
    """Average path after each event, as excess vs the benchmark (SPY, or the equal-weight
    universe when bench_series=(open, close) is given)."""
    O, H, L, C = (bars[k].to_numpy(dtype=float) for k in ("Open", "High", "Low", "Close"))
    cols = {c: j for j, c in enumerate(bars["Close"].columns)}
    pos = {d.strftime("%Y-%m-%d"): i for i, d in enumerate(bars["Close"].index)}
    if bench_series is not None:
        BO = bench_series[0].reindex(bars["Close"].index).to_numpy(dtype=float)
        BC = bench_series[1].reindex(bars["Close"].index).to_numpy(dtype=float)
    else:
        BO, BC = O[:, cols[bench]], C[:, cols[bench]]
    T = len(bars["Close"].index)
    out = []
    for key, label in (labels or EVENTS):
        paths, mae, mfe = [], [], []
        for d, t in events.get(key, []):
            i, j = pos.get(d), cols.get(t)
            if i is None or j is None or i + 1 >= T:
                continue
            e, eb = O[i + 1, j], BO[i + 1]
            if not (e > 0 and eb > 0):
                continue
            end = min(T, i + 1 + PATH_DAYS)
            p = np.full(PATH_DAYS, np.nan)
            p[: end - i - 1] = (C[i + 1:end, j] / e - 1) - (BC[i + 1:end] / eb - 1)
            paths.append(p)
            w = slice(i + 1, min(T, i + 21))
            mae.append(np.nanmin(L[w, j]) / e - 1)
            mfe.append(np.nanmax(H[w, j]) / e - 1)
        n = len(paths)
        row = {"key": key, "label": label, "n": n}
        if n >= 5:
            P = np.vstack(paths)
            cnt = np.sum(~np.isnan(P), axis=0)
            with np.errstate(all="ignore"), warnings.catch_warnings():
                warnings.simplefilter("ignore", RuntimeWarning)
                mean = np.nanmean(P, axis=0)
            valid = cnt >= max(5, n // 2)
            peak = int(np.nanargmax(np.where(valid, mean, -np.inf))) if valid.any() else None
            row.update({
                "mean_path": [None if not valid[k] else round(float(mean[k]), 5) for k in range(PATH_DAYS)],
                "peak_day": None if peak is None else peak + 1,
                "peak_excess": None if peak is None else float(mean[peak]),
                **{f"d{h}": (None if not valid[h - 1] else float(mean[h - 1])) for h in (5, 10, 20) if h <= PATH_DAYS},
                **{f"hit{h}": (None if not valid[h - 1] else float(np.nanmean(P[:, h - 1] > 0))) for h in (5, 10, 20)},
                "mae_median": float(np.nanmedian(mae)), "mfe_median": float(np.nanmedian(mfe)),
            })
            for h in (10, 20):                       # rough significance; events overlap, so treat as optimistic
                v = P[:, h - 1][~np.isnan(P[:, h - 1])]
                if len(v) >= 10 and v.std() > 0:
                    row[f"t{h}"] = float(v.mean() / v.std() * np.sqrt(len(v)))
            if peak is not None:
                winners = np.array([k for k in range(n) if not np.isnan(P[k, peak]) and P[k, peak] > 0])
                if len(winners) >= 5:
                    row["suggested_stop"] = float(-np.nanpercentile(np.array(mae)[winners], 20))
        out.append(row)
    return out


# ----------------------------------------------------------- tracker data

def cohorts(scored, era, fwd, top=10) -> list[dict]:
    live = set(era.get("live_dates") or [])
    out = []
    for d in sorted(scored):
        if d not in live:
            continue
        t = scored[d]
        picks = t[t["rank"] <= top].index
        row = {"asof": d, "n": int(len(picks)), "tickers": list(picks[:top])}
        ts = pd.Timestamp(d)
        for h in (1, *HORIZONS):
            if h in fwd and ts in fwd[h].index:
                v = fwd[h].loc[ts].reindex(picks).dropna()
                row[f"x{h}"] = float(v.mean()) if len(v) else None
                row[f"hit{h}"] = float((v > 0).mean()) if len(v) else None
        out.append(row)
    return out[::-1]


def movers(scored, bars, n=25) -> list[dict]:
    if not scored or bars["Close"].empty:
        return []
    d = max(scored)
    t = scored[d]
    picks = t[t["rank"] <= n].sort_values("rank")
    C = bars["Close"]
    ts = pd.Timestamp(d)
    if ts not in C.index:
        return []
    i = C.index.get_loc(ts)
    out = []
    for tk, r in picks.iterrows():
        if tk not in C.columns:
            continue
        c = C[tk]
        out.append({"ticker": tk, "rank": int(r["rank"]), "badges": r["badges"],
                    "close": None if pd.isna(c.iloc[i]) else float(c.iloc[i]),
                    "d1": float(c.iloc[i] / c.iloc[i - 1] - 1) if i >= 1 else None,
                    "d5": float(c.iloc[i] / c.iloc[i - 5] - 1) if i >= 5 else None})
    spy = C["SPY"] if "SPY" in C else None
    if spy is not None and i >= 1:
        out.append({"ticker": "SPY", "rank": None, "badges": "",
                    "close": float(spy.iloc[i]), "d1": float(spy.iloc[i] / spy.iloc[i - 1] - 1),
                    "d5": float(spy.iloc[i] / spy.iloc[i - 5] - 1) if i >= 5 else None})
    return out


# ------------------------------------------------------------------- main

def _clean(o):
    if isinstance(o, dict):
        return {k: _clean(v) for k, v in o.items()}
    if isinstance(o, (list, tuple)):
        return [_clean(v) for v in o]
    if isinstance(o, (np.floating, float)):
        return None if not math.isfinite(float(o)) else float(o)
    if isinstance(o, np.integer):
        return int(o)
    if isinstance(o, np.bool_):
        return bool(o)
    return o


def run(weights: str | None = None, universe: str | None = None) -> dict:
    cfg = load_profile(weights)
    con = storage.connect(db_path())
    try:
        bars = storage.load_bars(con)
        raw, meta, era, ew = load_universe_panel(con, bars, cfg, universe)
    finally:
        con.close()
    if raw.empty or bars["Close"].empty:
        raise LookupError("need snapshots and bars — run `python -m swingrank backfill` once")
    if "SPY" not in bars["Close"].columns:
        raise LookupError("SPY bars missing — rerun backfill")
    log.info("research: %d days in panel, %d days of bars", raw.index.get_level_values(0).nunique(),
             len(bars["Close"]))
    scored = scored_panel(raw, meta, cfg, era)
    fwd = forward_excess(bars, horizons=(1, *HORIZONS))
    ics = ic_report(raw, scored, fwd, cfg)
    sugg = suggest_weights(ics, cfg)
    ev_all = _events(scored, spy_regime(bars))
    ev = event_study(ev_all, bars, bench_series=ew)
    mkt = market_study(bars, ew[1])
    robust = robustness(ev_all, bars, ew)

    strategies = []
    live_start = (era.get("live") or {}).get("start")
    spy = bars["Close"]["SPY"]
    for name, s in paper.load_strategies().items():
        res = paper.simulate(s, scored, bars)
        strategies.append({"name": name, "label": s["label"], "rules": {"entry": s["entry"], "exit": s["exit"],
                                                                         "max_positions": s["max_positions"]},
                           "stats": paper.stats(res, spy, live_start, ew=ew[1]), "curve": paper.curve(res.equity, spy, ew[1]),
                           "open": res.open_positions, "actions": res.actions,
                           "recent_trades": res.trades[-15:][::-1]})
    out = _clean({
        "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "asof": max(scored), "era": {k: v for k, v in era.items() if k not in ("live_dates",)}, "ic": ics, "suggestions": sugg, "events": ev,
        "strategies": strategies, "cohorts": cohorts(scored, era, fwd), "movers": movers(scored, bars),
        "market": mkt, "robustness": robust,
    })
    research_file().write_text(json.dumps(out))
    log.info("research: wrote %s", research_file())
    return out


def load() -> dict | None:
    try:
        return json.loads(research_file().read_text())
    except (OSError, ValueError):
        return None
