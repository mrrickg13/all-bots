"""Nightly pipeline: fetch -> compute raw factors -> save point-in-time snapshot."""
from __future__ import annotations

import logging
from datetime import datetime, timezone

import pandas as pd

from . import storage
from .config import db_path, load_profile
from .factors import (REGISTRY, compute_congress_factors, compute_insider_factors,
                      compute_price_factors, compute_x_factors)

log = logging.getLogger(__name__)
META = ["name", "sector", "price", "adv20", "market_cap"]


def assemble(close, volume, bench, fund, trades, reddit, news) -> tuple[pd.DataFrame, pd.DataFrame]:
    pf = compute_price_factors(close, volume, bench)
    df = pf.join(fund.drop(columns=[c for c in fund.columns if c in pf.columns], errors="ignore"),
                 how="left")
    df = df.join(compute_insider_factors(trades, df.index), how="left")
    df["reddit_buzz_chg"] = reddit.reindex(df.index) if reddit is not None else float("nan")
    df["news_score_7d"] = news.reindex(df.index) if news is not None else float("nan")
    meta = df.reindex(columns=META)
    factors = df.reindex(columns=sorted(REGISTRY)).apply(pd.to_numeric, errors="coerce")
    return factors, meta


SLOW_SOURCES = {"fundamentals", "revisions"}
CARRY_DAYS = 7


def carry_forward(con, asof: str, factors: pd.DataFrame, meta: pd.DataFrame) -> int:
    """Fundamentals change quarterly, so when a ticker's fetch fails tonight, reuse its
    last stored values (up to CARRY_DAYS old) instead of leaving them blank. Edits in place."""
    slow = [f for f, d in REGISTRY.items() if d.source in SLOW_SOURCES and f in factors.columns]
    gaps = factors.index[factors[slow].isna().all(axis=1)]
    if not len(gaps):
        return 0
    vals, old_meta = storage.load_recent(con, asof, CARRY_DAYS, slow)
    n = 0
    for t in gaps:
        if t in vals.index and vals.loc[t].notna().any():
            factors.loc[t, slow] = vals.loc[t].reindex(slow).values
            n += 1
        if t in old_meta.index:
            for c in ("name", "sector"):
                if pd.isna(meta.at[t, c]):
                    meta.at[t, c] = old_meta.at[t, c]
    return n


def event_factors(con, asof: str, factors: pd.DataFrame, trades, notes: list) -> None:
    """Keep the insider/earnings event tables growing nightly, and use them for tonight's
    earnings factors so live and backfilled history share one definition."""
    import os
    from .providers import events
    events.ensure(con)
    if trades is not None:
        events.save_insider(con, trades)
        events.note_insider_coverage(con, asof)
    if os.environ.get("SWINGRANK_EARNINGS_NIGHTLY", "1") != "0":
        try:
            analyst = os.environ.get("SWINGRANK_ANALYST_NIGHTLY", "1") != "0"
            e, an = events.fetch_yahoo_events(list(factors.index), limit=8, analyst=analyst)
            events.save_earnings(con, e)
            events.save_analyst(con, an)
        except Exception as e:
            log.warning("earnings/analyst refresh failed: %s", e)
            notes.append("earnings/analyst refresh failed")
    ep = events.earnings_panel(con, [asof], list(factors.index))
    if len(ep):
        ep = ep.xs(asof, level="asof").reindex(factors.index)
        factors["days_since_earnings"] = ep["days_since_earnings"]
        factors["days_to_earnings"] = ep["days_to_earnings"]
        for c in events.GROWTH_COLS:
            factors[c] = ep[c]
        factors["earnings_surprise"] = ep["earnings_surprise"].combine_first(factors.get("earnings_surprise"))
    ap = events.analyst_panel(con, [asof], list(factors.index))
    if len(ap):
        factors["analyst_net_30d"] = ap.xs(asof, level="asof").reindex(factors.index)["analyst_net_30d"]


def congress_factors(con, asof: str, tickers, cfg: dict, demo: bool, notes: list) -> pd.DataFrame:
    from .providers import congress
    leaders = cfg.get("congress_leaders") or []
    if demo:
        from .providers import demo as d
        return compute_congress_factors(d.congress_trades(list(tickers)), tickers, leaders)
    key = congress.api_key()
    if not key:
        log.info("congress: DISCLOSED_CAPITOL_API_KEY not set, skipping (weight redistributes)")
        return compute_congress_factors(None, tickers)
    try:
        congress.sync(con, key)
    except Exception as e:
        log.warning("congress sync failed: %s", e)
        notes.append("congress sync failed")
    if not congress.has_recent_sync(con, asof):
        notes.append("congress data stale")
        return compute_congress_factors(None, tickers)
    return compute_congress_factors(congress.load(con, asof), tickers, leaders)


def x_factors(con, asof: str, tickers, demo: bool, notes: list) -> pd.DataFrame:
    from .providers import xposts
    if demo:
        from .providers import demo as d
        return compute_x_factors(d.x_mentions(list(tickers)), tickers)
    tok = xposts.token()
    if not tok:
        log.info("x: X_BEARER_TOKEN not set, skipping (weight redistributes)")
        return compute_x_factors(None, tickers)
    try:
        xposts.sync(con, tok, xposts.load_handles())
    except Exception as e:
        log.warning("x sync failed: %s", e)
        notes.append("x sync failed")
    if not xposts.last_sync_ok(con, asof):
        return compute_x_factors(None, tickers)
    return compute_x_factors(xposts.load_mentions(con, asof), tickers)


def run(demo: bool = False, limit: int | None = None, weights: str | None = None) -> str:
    started = datetime.now(timezone.utc).isoformat(timespec="seconds")
    cfg = load_profile(weights)
    notes = []

    if demo:
        from .providers import demo as d
        close, volume, bench, fund, trades, reddit, news = d.generate()
    else:
        from .providers import alt, yahoo
        from .providers.universe import load_universe
        tickers = load_universe(db_path().parent)
        if limit:
            tickers = tickers[:limit]
        log.info("universe: %d tickers", len(tickers))
        bars = yahoo.download_bars(sorted(set(tickers) | {"SPY"}))
        close, volume = bars["Close"].copy(), bars["Volume"].copy()
        if "SPY" not in close:
            raise RuntimeError("SPY benchmark download failed")
        bench = close.pop("SPY")
        volume = volume.drop(columns=["SPY"], errors="ignore")

        # Liquidity pre-filter (half the configured bar, so it can be loosened later)
        u = cfg.get("universe") or {}
        pf = compute_price_factors(close, volume, bench)
        liquid = pf[(pf.price >= 0.5 * u.get("min_price", 0)) &
                    (pf.adv20 >= 0.5 * u.get("min_avg_dollar_vol", 0))].index.tolist()
        log.info("liquid: %d of %d", len(liquid), len(pf))
        close, volume = close[liquid], volume[liquid]

        fund = yahoo.fetch_fundamentals(liquid)
        trades = alt.fetch_insider_trades()
        reddit = alt.fetch_reddit_buzz()
        news = alt.fetch_news_scores(liquid)
        for label, v in (("insider", trades), ("reddit", reddit), ("news", news)):
            if v is None:
                notes.append(f"{label} unavailable")

    factors, meta = assemble(close, volume, bench, fund, trades, reddit, news)
    asof = pd.Timestamp(close.index.max()).strftime("%Y-%m-%d")

    con = storage.connect(db_path())
    if not demo:
        event_factors(con, asof, factors, trades, notes)
    cong = congress_factors(con, asof, factors.index, cfg, demo, notes)
    factors[cong.columns] = cong
    xf = x_factors(con, asof, factors.index, demo, notes)
    factors[xf.columns] = xf
    if not demo:
        try:
            from . import expect
            pre = expect.nightly(con, factors, meta, asof)
            for c in pre.columns:
                factors[c] = pre[c].reindex(factors.index)
            if len(pre):
                notes.append(f"pre-earnings research on {len(pre)} upcoming reporters")
        except Exception as e:
            log.warning("expect failed: %s", e)
            notes.append("pre-earnings research failed")
    filled = carry_forward(con, asof, factors, meta)
    if filled:
        notes.append(f"fundamentals carried forward for {filled} tickers")
    storage.save_prices(con, close.iloc[-260:])
    if not demo:
        storage.save_bars(con, bars, tail=10)     # OHLC for tracking / paper trading (incl. SPY)
    storage.save_run(con, asof, factors, meta, started, demo, "; ".join(notes))
    con.close()
    log.info("saved snapshot %s: %d tickers, %d factors", asof, len(factors), factors.notna().any().sum())
    return asof
