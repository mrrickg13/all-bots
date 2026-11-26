"""Work backwards from a move: what fired before a stock ran, and does that signal usually work?

For each ticker:
  1. find the run inside the window: lowest close before the window's highest close;
  2. list everything SwingRank saw from LEAD days before the run started through its peak —
     earnings reports, analyst actions, insider and congress buys, elite-trader posts, price
     setups, and rank changes (rescored with today's weights);
  3. for every signal type, a base rate over the past year across the whole universe: when it
     fired, how often did the stock gain 15%+ within 20 days, vs any random stock-day?

Step 3 is the hindsight check. Looking backwards, almost every big mover had *something* fire
before it. What matters is whether that something is rare among the stocks that didn't move.
"""
from __future__ import annotations

import logging

import numpy as np
import pandas as pd

from . import research, storage
from .config import db_path, load_profile
from .scoring import score
from .survivorship import features

log = logging.getLogger(__name__)

LEAD = 20            # trading days before the run start that count as "before"
RUN_MIN = 0.08       # a 'run' must be at least +8% low-to-high inside the window
BIG = 0.15           # base rate target: +15% within 20 trading days
BASE_DAYS = 250      # base rates over roughly the last year

SIGNALS = {
    # event signals
    "earn_beat": "Earnings beat ≥ 5%",
    "earn_big_beat": "Earnings beat ≥ 15%",
    "earn_miss": "Earnings miss ≤ −5%",
    "analyst_up": "Analyst upgrade / target raise",
    "analyst_down": "Analyst downgrade / target cut",
    "insider_buy": "Insider open-market buy",
    "congress_buy": "Congress member bought (disclosed)",
    "x_post": "Elite trader posted the $cashtag",
    # price setups (first day true)
    "oversold": "Deep oversold (RSI < 30, 15%+ under 50-day)",
    "reclaim_50": "Reclaimed the 50-day average",
    "vol_up_2x": "Up day on 2× average volume",
    "new_high": "New 52-week closing high",
    "breakout": "52-week high on 1.5× volume, RS ≥ 80",
    "rs80": "RS rating crossed 80",
}


def _first(m: pd.DataFrame) -> pd.DataFrame:
    return m & ~m.shift(1, fill_value=False)


def price_signals(bars) -> dict[str, pd.DataFrame]:
    f = features(bars)
    C = bars["Close"]
    up = C.pct_change(fill_method=None) > 0
    return {
        "oversold": _first((f["rsi"] < 30) & (f["ext50"] <= -0.15)),
        "reclaim_50": _first(f["ext50"] > 0),
        "vol_up_2x": (f["vsurge"] >= 2.0) & up,
        "new_high": _first(f["new_high"]),
        "breakout": _first(f["new_high"] & (f["vsurge"] >= 1.5) & (f["rs"] >= 80)),
        "rs80": _first(f["rs"] >= 80),
    }


def event_signals(con, start: str, end: str) -> pd.DataFrame:
    """date, ticker, kind, detail — every dated event between start and end."""
    from .providers import events
    events.ensure(con)
    rows = []
    q = lambda sql: pd.read_sql(sql, con, params=(start, end))
    e = q("SELECT ticker, signal_date AS date, surprise, eps_act, eps_est FROM earnings "
          "WHERE eps_act IS NOT NULL AND signal_date BETWEEN ? AND ?")
    for r in e.itertuples(index=False):
        s = r.surprise
        det = f"EPS {r.eps_act:g} vs {r.eps_est:g} est" + ("" if pd.isna(s) else f" ({s:+.0%})")
        rows.append((r.date, r.ticker, "earnings", det))
        if pd.notna(s):
            if s >= 0.05:
                rows.append((r.date, r.ticker, "earn_beat", det))
            if s >= 0.15:
                rows.append((r.date, r.ticker, "earn_big_beat", det))
            if s <= -0.05:
                rows.append((r.date, r.ticker, "earn_miss", det))
    a = q("SELECT ticker, date, firm, action, to_grade, pt_prior, pt_current, score FROM analyst_actions "
          "WHERE date BETWEEN ? AND ?")
    for r in a.itertuples(index=False):
        pt = "" if pd.isna(r.pt_current) else (f" PT {r.pt_prior:g}→{r.pt_current:g}" if pd.notna(r.pt_prior) else f" PT {r.pt_current:g}")
        det = f"{r.firm}: {r.action} {r.to_grade or ''}{pt}".strip()
        kind = "analyst_up" if r.score > 0 else ("analyst_down" if r.score < 0 else "analyst_note")
        rows.append((r.date, r.ticker, kind, det))
    i = q("SELECT ticker, signal_date AS date, insider, side, value_usd FROM insider_trades "
          "WHERE signal_date BETWEEN ? AND ?")
    for r in i.itertuples(index=False):
        if r.side == "P":
            rows.append((r.date, r.ticker, "insider_buy", f"{r.insider} bought ${r.value_usd:,.0f}"))
    try:
        c = q("SELECT ticker, disclosure_date AS date, politician_name, trade_type, amount_low, amount_high "
              "FROM congress_trades WHERE disclosure_date BETWEEN ? AND ?")
        for r in c.itertuples(index=False):
            if "purchase" in str(r.trade_type).lower() or str(r.trade_type).lower() in ("p", "buy"):
                rows.append((str(r.date)[:10], r.ticker, "congress_buy",
                             f"{r.politician_name} ${r.amount_low:,.0f}–{r.amount_high:,.0f}"))
    except Exception:
        pass
    try:
        x = pd.read_sql("SELECT author, created_at, cashtags FROM x_posts WHERE substr(created_at,1,10) BETWEEN ? AND ?",
                        con, params=(start, end))
        for r in x.itertuples(index=False):
            for t in str(r.cashtags or "").replace(",", " ").split():
                rows.append((str(r.created_at)[:10], t.strip("$").upper(), "x_post", f"@{r.author}"))
    except Exception:
        pass
    df = pd.DataFrame(rows, columns=["date", "ticker", "kind", "detail"])
    df["date"] = pd.to_datetime(df["date"]).dt.normalize()
    return df


def find_run(close: pd.Series, start, end) -> dict | None:
    w = close.loc[start:end].dropna()
    if len(w) < 5:
        return None
    peak_d = w.idxmax()
    pre = w.loc[:peak_d]
    low_d = pre[pre <= pre.min() * 1.0001].index[-1]          # last time it sat at the low
    gain = float(w[peak_d] / w[low_d] - 1)
    return {"start": low_d, "peak": peak_d, "low_px": float(w[low_d]), "peak_px": float(w[peak_d]),
            "gain": gain, "window_ret": float(w.iloc[-1] / w.iloc[0] - 1)}


def forward_big(bars, h: int = 20, big: float = BIG) -> pd.DataFrame:
    """True where buying next open would have seen a close 15%+ higher within h days."""
    C, O = bars["Close"], bars["Open"]
    fut_max = C[::-1].rolling(h, min_periods=h).max()[::-1].shift(-1)
    return (fut_max / O.shift(-1) - 1) >= big


def ranks(con, days: list[pd.Timestamp], cfg: dict) -> pd.DataFrame:
    """days x tickers rank with today's weights (history days have price + event factors only)."""
    raw, meta, _ = research.load_panel(con)
    if raw.empty:
        return pd.DataFrame()
    rcfg = {**cfg, "universe": {**(cfg.get("universe") or {}), "min_coverage": 0}}
    have = set(raw.index.get_level_values(0))
    out = {}
    for d in days:
        k = d.strftime("%Y-%m-%d")
        if k in have:
            t, _ = score(raw.loc[k], meta.loc[k], rcfg, explain=False)
            out[d] = t["rank"]
    return pd.DataFrame(out).T


def run(tickers: list[str], days: int = 22, weights: str | None = None, with_ranks: bool = True) -> dict:
    tickers = [t.upper() for t in tickers]
    con = storage.connect(db_path())
    try:
        end_all = pd.read_sql("SELECT MAX(date) AS d FROM bars", con)["d"].iloc[0]
        start_load = (pd.Timestamp(end_all) - pd.Timedelta(days=int((BASE_DAYS + 330) * 1.5))).strftime("%Y-%m-%d")
        bars = storage.load_bars(con, start_load)
        C = bars["Close"]
        idx = C.index
        end = idx[-1]
        w_start = idx[max(0, len(idx) - days)]
        base_start = idx[max(0, len(idx) - BASE_DAYS - 20)]
        ev = event_signals(con, base_start.strftime("%Y-%m-%d"), end.strftime("%Y-%m-%d"))
        ps = price_signals(bars)
        rk = pd.DataFrame()
        if with_ranks:
            need = list(idx[max(0, len(idx) - days - LEAD - 5):])
            rk = ranks(con, need, load_profile(weights))
    finally:
        con.close()

    spy = C["SPY"] if "SPY" in C.columns else None
    traced = []
    for t in tickers:
        if t not in C.columns:
            traced.append({"ticker": t, "error": "no bars"})
            continue
        run_ = find_run(C[t], w_start, end)
        if not run_:
            traced.append({"ticker": t, "error": "not enough data"})
            continue
        s_i = idx.get_loc(run_["start"])
        lead_from = idx[max(0, s_i - LEAD)]
        timeline = []
        e = ev[(ev.ticker == t) & (ev.date >= lead_from) & (ev.date <= run_["peak"])]
        for r in e.itertuples(index=False):
            if r.kind in ("earn_beat", "earn_big_beat", "earn_miss"):
                continue                                  # shown once, as 'earnings', tagged below
            tags = {r.kind}
            if r.kind == "earnings":
                tags |= set(e[(e.date == r.date) & e.kind.isin(["earn_beat", "earn_big_beat", "earn_miss"])].kind)
            timeline.append({"date": r.date, "kind": r.kind, "detail": r.detail, "tags": tags})
        for k, m in ps.items():
            if t in m.columns:
                hits = m[t].loc[lead_from:run_["peak"]]
                for d in hits.index[hits.fillna(False).to_numpy(dtype=bool)]:
                    timeline.append({"date": d, "kind": k, "detail": SIGNALS[k], "tags": {k}})
        rank_info = {}
        if len(rk) and t in rk.columns:
            rs = rk[t]
            def at(d):
                v = rs.reindex([d]).iloc[0] if d in rs.index else np.nan
                return None if pd.isna(v) else int(v)
            rank_info = {"lead": at(lead_from), "start": at(run_["start"]), "peak": at(run_["peak"]),
                         "now": at(rs.index[-1])}
            for cut in (100, 25, 10):
                inside = rs.loc[lead_from:] <= cut
                first = inside[inside.fillna(False)].index
                if len(first):
                    timeline.append({"date": first[0], "kind": f"rank_top{cut}", "detail": f"entered SwingRank top {cut}",
                                     "tags": {f"rank_top{cut}"}})
        for x in timeline:
            x["phase"] = "before" if x["date"] < run_["start"] else ("start" if x["date"] == run_["start"] else "during")
        timeline.sort(key=lambda x: x["date"])
        spy_run = float(spy[run_["peak"]] / spy[run_["start"]] - 1) if spy is not None else None
        traced.append({"ticker": t, **run_, "spy_same_days": spy_run, "lead_from": lead_from,
                       "ranks": rank_info, "timeline": timeline})

    # base rates over the past year, whole universe
    big = forward_big(bars)
    base_rows = idx[(idx >= base_start) & (idx <= idx[max(0, len(idx) - 21)])]
    B = big.loc[base_rows].drop(columns=["SPY"], errors="ignore")
    valid = C.loc[base_rows].drop(columns=["SPY"], errors="ignore").notna() & B.notna()
    uncond = float(B[valid].stack().mean())
    base = []
    for k, label in SIGNALS.items():
        if k in ps:
            m = ps[k].loc[base_rows].reindex(columns=B.columns).fillna(False).astype(bool) & valid
            n = int(m.to_numpy().sum())
            p = float(B.where(m).stack().mean()) if n else None
        else:
            e = ev[(ev.kind == k)]
            e = e[e.date.isin(base_rows) & e.ticker.isin(B.columns)]
            e = e.drop_duplicates(["date", "ticker"])
            vals = [B.at[d, tk] for d, tk in zip(e.date, e.ticker) if pd.notna(B.at[d, tk])]
            n = len(vals)
            p = float(np.mean(vals)) if n else None
        movers = [x for x in traced if not x.get("error") and x["gain"] >= RUN_MIN]
        lead = sum(1 for x in movers if any(k in y["tags"] and y["phase"] in ("before", "start") for y in x.get("timeline", [])))
        during = sum(1 for x in movers if any(k in y["tags"] and y["phase"] == "during" for y in x.get("timeline", [])))
        base.append({"key": k, "label": label, "n": n, "p_big": p, "lift": (p / uncond) if p is not None and uncond else None,
                     "movers_before": lead, "movers_during": during})
    return {"window": [w_start.strftime("%Y-%m-%d"), end.strftime("%Y-%m-%d")], "lead_days": LEAD,
            "traced": traced, "base": base, "uncond_p_big": uncond, "big": BIG}


def print_report(out: dict) -> None:
    pc = lambda x: "—" if x is None else f"{x:+.1%}"
    print(f"window {out['window'][0]} → {out['window'][1]}   ('before' = up to {out['lead_days']} trading days "
          f"before the run's low)\n")
    for t in out["traced"]:
        if t.get("error"):
            print(f"{t['ticker']}: {t['error']}\n")
            continue
        r = t["ranks"]
        rk = " · ".join(f"{k} #{v}" for k, v in r.items() if v) if r else "no rank history"
        print(f"{t['ticker']}: {pc(t['gain'])} from {t['start']:%b %d} (${t['low_px']:.2f}) to {t['peak']:%b %d} "
              f"(${t['peak_px']:.2f})  · SPY {pc(t['spy_same_days'])}  · rank {rk}")
        if t["gain"] < RUN_MIN:
            print("   no real run in this window\n")
            continue
        if not t["timeline"]:
            print("   nothing on record before or during the run\n")
        for x in t["timeline"]:
            tag = {"before": "  before", "start": "→ start ", "during": "  during"}[x["phase"]]
            print(f"   {tag} {x['date']:%b %d}  {x['detail']}" if x["kind"] in SIGNALS and x["kind"] in
                  ("oversold", "reclaim_50", "vol_up_2x", "new_high", "breakout", "rs80")
                  else f"   {tag} {x['date']:%b %d}  [{x['kind']}] {x['detail']}")
        print()
    n = sum(1 for t in out["traced"] if not t.get("error") and t["gain"] >= RUN_MIN)
    print(f"which signals came first, and do they usually work?  (past year, whole universe: any stock-day "
          f"has a {out['uncond_p_big']:.1%} chance of +{out['big']:.0%} within 20 days)")
    print(f"  {'signal':<46}{'movers: before':>15}{'during':>8}{'fired':>8}{'→ +15% in 20d':>15}{'lift':>7}")
    for b in sorted(out["base"], key=lambda b: -(b["movers_before"] or 0)):
        p = "—" if b["p_big"] is None else f"{b['p_big']:.1%}"
        lift = "—" if b["lift"] is None else f"{b['lift']:.1f}×"
        print(f"  {b['label'][:46]:<46}{str(b['movers_before']) + '/' + str(n):>15}{b['movers_during']:>8}"
              f"{b['n']:>8}{p:>15}{lift:>7}")
    print("\n  lift = how much more often than a random stock-day the signal led to +15% within 20 days.\n"
          "  A signal most movers had but with lift near 1× is hindsight, not a predictor.")
