"""Chart patterns, tested the honest way: do they come BEFORE an upswing?

Rule-based versions of the bullish setups pattern screeners sell (flags, tight bases, cup-and-handle,
double bottoms, breakouts, pullbacks, gaps), built only from daily bars up to the signal day.
A signal fires on the FIRST day a pattern completes (the breakout day), so there's no lookahead
and no repeat signals while price stays above the level.

Every signal is graded as a trade: buy next open; +gain if that comes first, -stop if the stop
comes first, else the close `days` later (defaults +10% / -7% / 20 days from weights `upswing:`).
That gives the expected return per trade, not just a win rate.

  .venv/bin/python -m swingrank.patterns history        # 7 years, S&P 500 as of each day, held-out split
  .venv/bin/python -m swingrank.patterns today          # patterns that fired on the latest bar
  .venv/bin/python -m swingrank.patterns today --days 5 # ... over the last 5 bars
"""
from __future__ import annotations

import argparse
import json
import logging
import math
from datetime import datetime, timezone

import numpy as np
import pandas as pd

from . import storage
from .config import db_path, load_profile
from .upswing import _bars, _js, outcomes, params

log = logging.getLogger("swingrank")

MIN_PRICE = 5.0


# ------------------------------------------------------------------ helpers

def _first(cond: pd.DataFrame) -> pd.DataFrame:
    """True only on the first day of a run of True (a new signal, not a continuing one)."""
    c = cond.fillna(False).astype(bool)
    return c & ~c.shift(1, fill_value=False)


def _ctx(bars: dict) -> dict:
    O, H, L, C, V = (bars[k] for k in ("Open", "High", "Low", "Close", "Volume"))
    C = C.ffill(limit=3)
    ma20, ma50, ma200 = C.rolling(20).mean(), C.rolling(50).mean(), C.rolling(200).mean()
    pc = C.shift()
    tr = np.maximum(np.maximum(H - L, (H - pc).abs()), (L - pc).abs())
    return {"O": O, "H": H, "L": L, "C": C, "V": V, "ma20": ma20, "ma50": ma50, "ma200": ma200,
            "vavg50": V.rolling(50).mean().shift(1), "atr10": tr.rolling(10).mean(), "atr50": tr.rolling(50).mean(),
            "uptrend": (C > ma200) & (ma50 > ma200)}


# ------------------------------------------------------------------ detectors
# Each returns a bool frame: True on the signal (breakout) day. All windows end at t-1 or t.

def bull_flag(x: dict) -> pd.DataFrame:
    """Pole: +15% or more over the 20 days before the flag. Flag: last 10 days in a tight range
    (<= 12% high-to-low), drifting flat-to-down (-8%..+2%). Signal: close above the flag's high."""
    C, H, L = x["C"], x["H"], x["L"]
    pole = C.shift(10) / C.shift(30) - 1 >= 0.15
    fh, fl = H.shift(1).rolling(10).max(), L.shift(1).rolling(10).min()
    tight = fh / fl - 1 <= 0.12
    drift = C.shift(1) / C.shift(10) - 1
    flat = (drift >= -0.08) & (drift <= 0.02)
    return _first(pole & tight & flat & (C > fh))


def tight_base(x: dict) -> pd.DataFrame:
    """Volatility contraction in an uptrend (Minervini-style VCP, simplified): 20-day range <= 10%
    and 10-day ATR under 70% of the 50-day ATR. Signal: close above the 20-day high."""
    C, H, L = x["C"], x["H"], x["L"]
    bh, bl = H.shift(1).rolling(20).max(), L.shift(1).rolling(20).min()
    calm = (bh / bl - 1 <= 0.10) & (x["atr10"].shift(1) < 0.7 * x["atr50"].shift(1))
    return _first(x["uptrend"].shift(1) & calm & (C > bh))


def cup_handle(x: dict) -> pd.DataFrame:
    """Left lip = highest high 25-65 days ago. Cup: the low between then and the handle is 12-35%
    below the lip. Handle: last 8 days within 8% and in the upper part of the cup (low >= lip -12%).
    Signal: close above both the lip and the handle's high."""
    C, H, L = x["C"], x["H"], x["L"]
    lip = H.shift(25).rolling(40).max()
    cup_low = L.shift(8).rolling(50).min()
    depth = 1 - cup_low / lip
    hh, hl = H.shift(1).rolling(8).max(), L.shift(1).rolling(8).min()
    handle = (hh / hl - 1 <= 0.08) & (hl >= lip * 0.88) & (hh <= lip * 1.02)
    return _first((depth >= 0.12) & (depth <= 0.35) & handle & (C > lip) & (C > hh))


def double_bottom(x: dict) -> pd.DataFrame:
    """Two lows within 3% of each other (one 30-60 days ago, one 5-25 days ago), a middle peak at
    least 10% above them. Signal: close above the middle peak."""
    C, H, L = x["C"], x["H"], x["L"]
    low1 = L.shift(30).rolling(31).min()
    low2 = L.shift(5).rolling(21).min()
    peak = H.shift(5).rolling(30).max()
    close_lows = (low2 / low1 - 1).abs() <= 0.03
    tall = peak >= np.maximum(low1, low2) * 1.10
    return _first(close_lows & tall & (C > peak) & (C.shift(1) <= peak))


def high_52w_breakout(x: dict) -> pd.DataFrame:
    """Close at a new 52-week closing high after at least 20 days without one."""
    C = x["C"]
    prior = C.shift(1).rolling(251, min_periods=200).max()
    quiet = (C.shift(1) < prior.shift(1)).rolling(20).sum() >= 20
    return _first((C > prior) & quiet)


def pullback_50ma(x: dict) -> pd.DataFrame:
    """Uptrend stock that was 8%+ above its 50-day average in the last 15 days, pulls back to touch
    it (low within 1.5%) and closes above it."""
    C, L, ma50 = x["C"], x["L"], x["ma50"]
    extended = (C.shift(1) / ma50.shift(1) - 1).rolling(15).max() >= 0.08
    touch = L <= ma50 * 1.015
    return _first(x["uptrend"] & extended & touch & (C > ma50))


def gap_up(x: dict) -> pd.DataFrame:
    """Opens 4%+ above the prior high on 2x average volume and closes in the top half of the day."""
    O, H, L, C, V = x["O"], x["H"], x["L"], x["C"], x["V"]
    rng = (H - L).replace(0, np.nan)
    return (O >= H.shift(1) * 1.04) & (V >= 2 * x["vavg50"]) & ((C - L) / rng >= 0.5)


def with_volume(fn, mult: float = 1.5):
    def f(x):
        return fn(x) & (x["V"] >= mult * x["vavg50"])
    f.__doc__ = f"{fn.__doc__.strip()}\nPlus volume >= {mult}x the 50-day average on the signal day."
    return f


def in_uptrend(fn):
    def f(x):
        return fn(x) & x["uptrend"]
    f.__doc__ = f"{fn.__doc__.strip()}\nOnly when price > 200-day and 50-day > 200-day average."
    return f


PATTERNS = {
    "Bull flag": bull_flag,
    "Bull flag + volume": with_volume(bull_flag),
    "Tight base breakout": tight_base,
    "Tight base breakout + volume": with_volume(tight_base),
    "Cup and handle": cup_handle,
    "Cup and handle + volume": with_volume(cup_handle),
    "Double bottom": double_bottom,
    "Double bottom in uptrend": in_uptrend(double_bottom),
    "52-week high breakout": high_52w_breakout,
    "52-week high breakout + volume": with_volume(high_52w_breakout),
    "Pullback to 50-day in uptrend": pullback_50ma,
    "Gap up on volume": gap_up,
}


def detect(bars: dict, names=None) -> dict[str, pd.DataFrame]:
    x = _ctx(bars)
    ok = (x["C"] >= MIN_PRICE)
    out = {}
    for n, fn in PATTERNS.items():
        if names and n not in names:
            continue
        out[n] = (fn(x).fillna(False).astype(bool) & ok).drop(columns=["SPY"], errors="ignore")
    return out


# ------------------------------------------------------------------ grading

def trade_returns(o: dict, p: dict) -> pd.DataFrame:
    """Per signal: +gain if up first, -stop if stopped first, else the close `days` later. NaN until known."""
    r = o["ret"].copy()
    r = r.mask(o["up_now"] == 1, p["gain"]).mask(o["dn_now"] == 1, -p["stop"])
    return r.where(o["matured"] | (o["up_now"] == 1) | (o["dn_now"] == 1))


def _block_t(diff: pd.Series) -> float | None:
    """t-stat across calendar months (events cluster, so days aren't independent)."""
    m = diff.dropna()
    if m.empty:
        return None
    m = m.groupby(m.index.to_period("M")).mean()
    if len(m) < 4 or m.std() == 0:
        return None
    return float(m.mean() / m.std() * math.sqrt(len(m)))


def history(weights: str | None = None, holdout: float = 0.4, universe: str | None = None) -> dict:
    from . import research
    cfg = load_profile(weights)
    p = params(cfg)
    con = storage.connect(db_path())
    try:
        bars = _bars(con)
    finally:
        con.close()
    C = bars["Close"]
    o = outcomes(bars["Open"], bars["High"], bars["Low"], C, p["gain"], p["stop"], p["days"])
    mat = o["matured"].drop(columns=["SPY"], errors="ignore")
    hit = o["hit"].drop(columns=["SPY"], errors="ignore").where(mat)
    tr = trade_returns(o, p).drop(columns=["SPY"], errors="ignore").where(mat)
    stop = o["dn_now"].drop(columns=["SPY"], errors="ignore").where(mat)
    mode = research.universe_mode(cfg, universe)
    label = research.UNIVERSES.get(mode, mode)
    try:
        mask = research.membership_mask(mode, C.index, hit.columns)
    except Exception as e:
        log.warning("patterns: %s universe unavailable (%s) - using all tickers", mode, e)
        mask, label = None, label + " (unavailable - all tickers used)"
    member = (mask.reindex(index=C.index, columns=hit.columns).fillna(False).astype(bool)
              if mask is not None else pd.DataFrame(True, index=C.index, columns=hit.columns))
    member &= (C.drop(columns=["SPY"], errors="ignore") >= MIN_PRICE) & hit.notna()
    # need 252 days of history for the 52-week and 200-day rules
    start = C.index[min(len(C.index) - 1, 260)]
    member.loc[member.index < start] = False
    days = member.index[member.any(axis=1)]
    if len(days) < 120:
        raise SystemExit(f"only {len(days)} usable days - need more stored bars")
    cut = days[int(len(days) * (1 - holdout))]
    base_hit = hit.where(member).mean(axis=1)
    base_tr = tr.where(member).mean(axis=1)
    base_stop = stop.where(member).mean(axis=1)
    sig = detect(bars)
    rows = []
    for name, E in sig.items():
        E = E.reindex(index=C.index, columns=hit.columns).fillna(False) & member
        r = {"name": name, "doc": (PATTERNS[name].__doc__ or "").strip()}
        for lab, sel in (("train", (C.index >= days[0]) & (C.index < cut)), ("test", C.index >= cut)):
            Es = E.loc[sel]
            n = int(Es.values.sum())
            h, t_, s_ = hit.loc[sel].where(Es), tr.loc[sel].where(Es), stop.loc[sel].where(Es)
            day_n = Es.sum(axis=1)
            day_ret = t_.sum(axis=1) / day_n.replace(0, np.nan)
            diff = (day_ret - base_tr.loc[sel]).where(day_n > 0)
            bh = float((base_hit.loc[sel] * day_n).sum() / day_n.sum()) if n else None   # base on the same days
            bt = float((base_tr.loc[sel] * day_n).sum() / day_n.sum()) if n else None
            r[lab] = {"n": n, "hit": float(np.nanmean(h.values)) if n else None, "base_hit": bh,
                      "stopped": float(np.nanmean(s_.values)) if n else None,
                      "trade": float(np.nanmean(t_.values)) if n else None, "base_trade": bt,
                      "t": _block_t(diff)}
        rows.append(r)
    rep = {"generated": datetime.now(timezone.utc).isoformat(timespec="seconds"), "upswing": p, "universe": label,
           "first": str(days[0].date()), "last": str(days[-1].date()), "holdout_from": str(cut.date()), "rows": rows}
    path = db_path().parent / "patterns_history.json"
    path.write_text(json.dumps(rep, indent=1, default=_js))
    rep["_path"] = str(path)
    return rep


def verdict(r: dict) -> str:
    tr, te = r["train"], r["test"]
    if not tr["n"] or not te["n"] or tr["trade"] is None or te["trade"] is None:
        return "too few"
    if te["n"] < 30:
        return "too few"
    edge_tr, edge_te = tr["trade"] - tr["base_trade"], te["trade"] - te["base_trade"]
    if edge_tr > 0 and edge_te > 0 and (te["t"] or 0) >= 2:
        return "HOLDS UP"
    if edge_tr > 0 and edge_te > 0:
        return "weak +"
    if edge_tr < 0 and edge_te < 0:
        return "hurts"
    return "mixed"


def print_history(rep: dict) -> None:
    p = rep["upswing"]
    print(f"Chart patterns vs upswings: buy next open, +{p['gain']:.0%} first = win, -{p['stop']:.0%} first = loss, "
          f"else day-{p['days']} close")
    print(f"{rep['universe']}; {rep['first']} -> {rep['last']}; held-out from {rep['holdout_from']}\n")
    print("'trade' = average result per signal under that rule; 'base' = average stock on the same days.")
    print(f"  {'pattern':<32}{'signals':>9}{'win':>6}{'base':>6}{'stop':>6}{'trade':>8}{'base':>7}{'edge':>7}{'t':>6}  verdict")
    print(f"  {'':<32}{'(held-out period; train in JSON)':>40}")
    for r in sorted(rep["rows"], key=lambda r: -((r["test"]["trade"] or -9) - (r["test"]["base_trade"] or 0))):
        te = r["test"]
        f = lambda v, s=False: "   -" if v is None else (f"{v:+.1%}" if s else f"{v:.0%}")
        edge = None if te["trade"] is None else te["trade"] - te["base_trade"]
        t = "  -" if te["t"] is None else f"{te['t']:+.1f}"
        print(f"  {r['name']:<32}{te['n']:>9}{f(te['hit']):>6}{f(te['base_hit']):>6}{f(te['stopped']):>6}"
              f"{f(te['trade'], True):>8}{f(te['base_trade'], True):>7}{f(edge, True):>7}{t:>6}  {verdict(r)}")
    print("\nSame patterns in the training period (earlier dates):")
    for r in rep["rows"]:
        tr = r["train"]
        if tr["trade"] is None:
            continue
        print(f"  {r['name']:<32}{tr['n']:>9}  win {tr['hit']:.0%} vs {tr['base_hit']:.0%}   "
              f"trade {tr['trade']:+.1%} vs {tr['base_trade']:+.1%}")
    good = [r for r in rep["rows"] if verdict(r) == "HOLDS UP"]
    print()
    if good:
        print("Held up on unseen dates (better than the average stock in both periods, t >= 2): "
              + ", ".join(r["name"] for r in good))
        print("Next step: add the best one to SwingRank as a factor at weight 0 and let the live grade confirm it.")
    else:
        print("No pattern beat simply buying the average stock on the same days, in both periods.")
        print("That's the honest answer for pattern-screener signals on these rules, before costs.")


# ------------------------------------------------------------------ today's signals

def today(weights: str | None = None, last: int = 1) -> pd.DataFrame:
    con = storage.connect(db_path())
    try:
        start = (pd.Timestamp.today() - pd.Timedelta(days=500)).strftime("%Y-%m-%d")
        bars = _bars(con, start)
    finally:
        con.close()
    sig = detect(bars)
    days = bars["Close"].index[-last:]
    rows = []
    for name, E in sig.items():
        for d in days:
            for tk in E.columns[E.loc[d].values]:
                rows.append({"date": d.date(), "pattern": name, "ticker": tk, "close": float(bars["Close"].at[d, tk])})
    return pd.DataFrame(rows)


def main(argv=None):
    logging.basicConfig(level=logging.WARNING, format="%(levelname)s %(message)s")
    import warnings
    warnings.filterwarnings("ignore")
    ap = argparse.ArgumentParser(prog="swingrank.patterns", description="Chart patterns vs upswings")
    ap.add_argument("mode", choices=["history", "today"])
    ap.add_argument("--weights")
    ap.add_argument("--holdout", type=float, default=0.4)
    ap.add_argument("--universe", choices=["pit500", "all", "sp500"])
    ap.add_argument("--days", type=int, default=1, help="today: look back this many bars")
    a = ap.parse_args(argv)
    if a.mode == "history":
        rep = history(a.weights, a.holdout, a.universe)
        print_history(rep)
        print(f"\nsaved {rep['_path']}")
    else:
        df = today(a.weights, a.days)
        if df.empty:
            print("No patterns fired.")
        else:
            for (d, n), g in df.groupby(["date", "pattern"]):
                print(f"{d}  {n:<32} {', '.join(g['ticker'])}")


if __name__ == "__main__":
    main()
