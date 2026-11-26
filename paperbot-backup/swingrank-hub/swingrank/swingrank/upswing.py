"""Upswing: does a high score come BEFORE a stock runs?

An upswing = buy at the next day's open, then price trades +gain above entry before it trades
-stop below it, within `days` trading days (daily highs/lows; a day that touches both counts as a
stop, to stay conservative). Defaults: +10% before -7% within 20 days; change under `upswing:` in
the weights file.

Two reports:
  live     grades every real SwingRank run since day one with the CURRENT weights. The only honest
           test of the fundamentals / revisions / Congress / X / sentiment pillars, which can't be
           rebuilt for past dates. Grows each night.     -> data/upswing_live.json
  history  tests momentum designs on the stored daily bars (price-only, so 1-2+ years of dates),
           S&P 500 members as of each day, first 60% of dates vs the held-out last 40%.
                                                         -> data/upswing_history.json
"""
from __future__ import annotations

import json
import logging
import math
from datetime import datetime, timezone

import numpy as np
import pandas as pd

from . import storage
from .config import db_path, load_profile
from .scoring import score

log = logging.getLogger("swingrank")
DEFAULT = {"gain": 0.10, "stop": 0.07, "days": 20}


def params(cfg: dict) -> dict:
    return {**DEFAULT, **(cfg.get("upswing") or {})}


# ------------------------------------------------------------------ outcomes

def outcomes(O: pd.DataFrame, H: pd.DataFrame, L: pd.DataFrame, C: pd.DataFrame,
             gain: float, stop: float, days: int) -> dict[str, pd.DataFrame]:
    """Wide frames (dates x tickers), indexed by SIGNAL date (entry = next day's open).

    hit      1 = +gain came first, 0 = stop came first or nothing within `days`, NaN = still open
    up_now   1 if +gain was touched first (so far), else 0
    dn_now   1 if the stop was touched first (so far), else 0
    ret      close `days` later / entry - 1 (NaN until then)
    ret_now  latest close / entry - 1
    matured  the full `days` window has passed
    """
    entry = O.shift(-1)
    entry = entry.where(entry > 0)
    first = pd.DataFrame(0.0, index=C.index, columns=C.columns)     # +1 up first, -1 stop first, 0 neither yet
    for k in range(1, days + 1):
        hi, lo = H.shift(-k), L.shift(-k)
        open_ = first.eq(0)
        dn = (lo <= entry * (1 - stop)).fillna(False) & open_
        up = (hi >= entry * (1 + gain)).fillna(False) & open_ & ~dn      # same-day touch of both = stop
        first = first.mask(dn, -1.0).mask(up, 1.0)
    has = entry.notna()
    matured = C.shift(-days).notna() & has
    hit = first.eq(1).astype(float).where(first.ne(0) | matured).where(has)
    last = C.ffill().iloc[-1]
    return {"hit": hit, "up_now": first.eq(1).astype(float).where(has),
            "dn_now": first.eq(-1).astype(float).where(has),
            "ret": (C.shift(-days) / entry - 1), "ret_now": (last / entry - 1).where(has),
            "matured": matured}


def _bars(con, start: str | None = None):
    b = storage.load_bars(con, start)
    if b["Close"].empty:
        raise SystemExit("no daily bars stored - run `python -m swingrank backfill` once")
    return b


# ------------------------------------------------------------------ live grade

def full_runs(con) -> list[str]:
    rows = con.execute("SELECT asof, n_tickers, demo FROM runs ORDER BY asof").fetchall()
    if not rows:
        return []
    big = max(n or 0 for _, n, _ in rows)
    return [a for a, n, demo in rows if not demo and (n or 0) >= big / 2]


def live(weights: str | None = None, buckets: int = 10, as_shown: bool = False) -> dict:
    """as_shown=True grades the rankings saved each night (what the dashboard showed, with that
    night's weights) instead of re-scoring every snapshot with today's weights."""
    cfg = load_profile(weights)
    p = params(cfg)
    con = storage.connect(db_path())
    try:
        runs = saved_dates(con) if as_shown else full_runs(con)
        if not runs:
            raise SystemExit("no saved rankings yet - they start with the next nightly run"
                             if as_shown else "no full SwingRank runs yet")
        bars = _bars(con, (pd.Timestamp(runs[0]) - pd.Timedelta(days=10)).strftime("%Y-%m-%d"))
        frames = []
        for d in runs:
            if as_shown:
                t = saved_ranking(con, d)
            else:
                raw, meta = storage.load_snapshot(con, d)
                t, _ = score(raw, meta, cfg, explain=False)
            t = t[t["rank"].notna()]
            if t.empty:
                continue
            f = t[["rank", "total", *[c for c in t.columns if c.startswith("pillar_")]]].copy()
            f["asof"] = d
            frames.append(f)
    finally:
        con.close()
    O, H, L, C = (bars[k] for k in ("Open", "High", "Low", "Close"))
    out = outcomes(O, H, L, C, p["gain"], p["stop"], p["days"])
    panel = pd.concat(frames).reset_index().rename(columns={"index": "ticker"})
    idx = C.index
    def at(name, d, tickers):
        ts = idx[idx <= pd.Timestamp(d)]
        if len(ts) == 0:
            return pd.Series(np.nan, index=tickers)
        return out[name].loc[ts[-1]].reindex(tickers)
    parts = []
    for d, g in panel.groupby("asof"):
        g = g.set_index("ticker")
        for k in ("hit", "up_now", "dn_now", "ret", "ret_now"):
            g[k] = at(k, d, g.index).values
        n = len(g)
        g["bucket"] = np.minimum(((g["rank"] - 1) / n * buckets).astype(int), buckets - 1)
        parts.append(g.reset_index())
    df = pd.concat(parts, ignore_index=True)
    rep = _live_report(df, p, buckets, runs)
    rep["source"] = "saved nightly rankings (as shown)" if as_shown else "every run re-scored with today's weights"
    path = db_path().parent / ("upswing_live_as_shown.json" if as_shown else "upswing_live.json")
    path.write_text(json.dumps(rep, indent=1, default=_js))
    rep["_path"] = str(path)
    return rep


def _js(o):
    if isinstance(o, (np.floating, float)):
        return None if not math.isfinite(o) else float(o)
    if isinstance(o, np.integer):
        return int(o)
    return str(o)


def _rate(s: pd.Series):
    s = s.dropna()
    return (float(s.mean()), int(len(s))) if len(s) else (None, 0)


def _live_report(df: pd.DataFrame, p: dict, buckets: int, runs: list[str]) -> dict:
    mat = df[df["hit"].notna() & df["ret"].notna()]
    base_now = float(df["up_now"].mean())
    base_mat = _rate(mat["hit"])[0]
    rows = []
    for b in range(buckets):
        g, m = df[df["bucket"] == b], mat[mat["bucket"] == b]
        rows.append({"bucket": b + 1, "n": int(len(g)),
                     "up_so_far": float(g["up_now"].mean()) if len(g) else None,
                     "stopped_so_far": float(g["dn_now"].mean()) if len(g) else None,
                     "ret_so_far": float(g["ret_now"].mean()) if len(g) else None,
                     "matured": int(len(m)), "hit": _rate(m["hit"])[0],
                     "ret": float(m["ret"].mean()) if len(m) else None})
    pil = []
    for c in ["total", *sorted(c for c in df.columns if c.startswith("pillar_"))]:
        rows_c = {"name": c}
        for label, data, col in (("so_far", df, "up_now"), ("matured", mat, "hit")):
            if data.empty:
                continue
            q = data.groupby("asof")[c].rank(pct=True)
            top, bot = data.loc[q > 0.8, col].mean(), data.loc[q <= 0.2, col].mean()
            rows_c[f"top_{label}"], rows_c[f"bottom_{label}"] = top, bot
        pil.append(rows_c)
    days_in = (pd.Timestamp(runs[-1]) - pd.Timestamp(runs[0])).days
    return {"generated": datetime.now(timezone.utc).isoformat(timespec="seconds"), "upswing": p,
            "runs": len(runs), "first": runs[0], "last": runs[-1], "calendar_days": days_in,
            "base_up_so_far": base_now, "base_hit_matured": base_mat, "matured_rows": int(len(mat)),
            "buckets": rows, "pillars": pil}


def print_live(rep: dict) -> None:
    p = rep["upswing"]
    print(f"Live grade ({rep.get('source', '')}): {rep['runs']} SwingRank runs, {rep['first']} -> {rep['last']}   "
          f"upswing = +{p['gain']:.0%} before -{p['stop']:.0%} within {p['days']} trading days\n")
    print("By score decile (1 = top 10% of the ranking). 'So far' counts every run, including ones")
    print("whose 20-day window is still open - fair between deciles because they share the same dates.\n")
    print(f"{'decile':>6} {'rows':>6} {'up so far':>10} {'stopped':>8} {'ret so far':>11} {'matured':>8} {'hit':>6} {'20d ret':>8}")
    for r in rep["buckets"]:
        f = lambda v, pct=True: "   -" if v is None else (f"{v:.0%}" if pct else f"{v:+.1%}")
        print(f"{r['bucket']:>6} {r['n']:>6} {f(r['up_so_far']):>10} {f(r['stopped_so_far']):>8} "
              f"{f(r['ret_so_far'], False):>11} {r['matured']:>8} {f(r['hit']):>6} {f(r['ret'], False):>8}")
    print(f"\n  all ranked: up so far {rep['base_up_so_far']:.0%}"
          + (f", matured hit rate {rep['base_hit_matured']:.0%} on {rep['matured_rows']} rows" if rep["base_hit_matured"] is not None
             else "   (no 20-day window has finished yet)"))
    print("\nBy pillar: share already up-first in the top 20% vs bottom 20% of that pillar")
    print(f"  {'pillar':<26}{'top':>7}{'bottom':>8}{'gap':>7}")
    for r in sorted(rep["pillars"], key=lambda r: -((r.get('top_so_far') or 0) - (r.get('bottom_so_far') or 0))):
        t, b = r.get("top_so_far"), r.get("bottom_so_far")
        if t is None or b is None or (isinstance(t, float) and math.isnan(t)):
            continue
        print(f"  {r['name'].replace('pillar_', ''):<26}{t:7.0%}{b:8.0%}{t - b:+7.0%}")
    if rep["calendar_days"] < 60:
        print(f"\nOnly {rep['calendar_days']} days of runs, and overlapping ones: read this as a direction, "
              "not proof. Give it 6-8 weeks before moving weights on it.")


# ------------------------------------------------------------------ history test

def _pct(X: pd.DataFrame, sectors: pd.Series | None, min_group: int = 8) -> pd.DataFrame:
    """Row-wise percentile (0-100), optionally within sector."""
    uni = (X.rank(axis=1) - 0.5).div(X.count(axis=1), axis=0) * 100
    if sectors is None:
        return uni
    s = sectors.reindex(X.columns)
    T = X.T
    g = T.groupby(s.values)
    r = g.rank()
    cnt = g.transform("count")
    sec = ((r - 0.5) / cnt * 100).T.reindex(columns=X.columns)
    return sec.where(cnt.T.reindex(columns=X.columns) >= min_group, uni)


def price_panel(bars: dict) -> dict[str, pd.DataFrame]:
    C, V = bars["Close"].ffill(limit=3), bars["Volume"]
    spy = C["SPY"]
    C = C.drop(columns=["SPY"])
    out = {}
    out["ret_1m"] = C / C.shift(21) - 1
    out["ret_3m"] = C / C.shift(63) - 1
    out["rs_vs_spy"] = out["ret_3m"].sub(spy / spy.shift(63) - 1, axis=0)
    out["mom_12_1"] = C.shift(21) / C.shift(252) - 1
    ma50, ma200 = C.rolling(50).mean(), C.rolling(200).mean()
    out["above_50_200dma"] = ((C > ma50).astype(float) + (C > ma200).astype(float)
                              + (ma50 > ma200).astype(float)).where(ma200.notna())
    d = C.diff()
    gain = d.clip(lower=0).ewm(alpha=1 / 14, adjust=False).mean()
    loss = (-d.clip(upper=0)).ewm(alpha=1 / 14, adjust=False).mean()
    rsi = 100 - 100 / (1 + gain / loss.replace(0, np.nan))
    out["rsi_out_of_zone"] = -np.maximum(np.maximum(50 - rsi, rsi - 75), 0)   # sign: higher = better
    out["high_52w_pct"] = C / C.rolling(252, min_periods=200).max()
    out["ret_5d_pullback"] = -(C / C.shift(5) - 1)
    out["extension_50dma_low"] = -(C / ma50 - 1)
    return out


def _composite(P: dict, weights: dict, sectors) -> pd.DataFrame:
    num, den = 0, 0
    for f, w in weights.items():
        if f not in P or not w:
            continue
        S = _pct(P[f], sectors)
        num = num + S.fillna(0) * w
        den = den + S.notna() * w
    return num / den.replace(0, np.nan)


def variants(cfg: dict, P: dict) -> dict[str, tuple[dict, bool]]:
    """name -> (factor weights, rank within sector?)."""
    alias = {"extension_50dma": "extension_50dma_low"}            # panel stores these higher = better
    flipped = set(cfg.get("flip") or [])
    cur = {}
    for f, w in ((cfg.get("factors") or {}).get("momentum") or {}).items():
        if not w:
            continue
        f = "ret_1m_rev" if (f == "ret_1m" and f in flipped) else alias.get(f, f)
        if f in P:
            cur[f] = w
    mode = (cfg.get("normalize_by_pillar") or {}).get("momentum", cfg.get("normalize", "sector_percentile"))
    cur_sector = mode == "sector_percentile"            # match how the live score ranks momentum
    v = {
        "Current momentum pillar": (cur, cur_sector),
        "Current, ranked within sector": (cur, True),
        "Current, ranked across all stocks": (cur, False),
        "Current, but 1-month return reversed": ({**{k: w for k, w in cur.items() if k not in ("ret_1m", "ret_1m_rev")},
                                                   "ret_1m_rev": cur.get("ret_1m", cur.get("ret_1m_rev", 2))}, True),
        "12-1 momentum only": ({"mom_12_1": 1}, False),
        "12-1 + 3m RS + trend (all stocks)": ({"mom_12_1": 3, "rs_vs_spy": 2, "above_50_200dma": 2}, False),
        "12-1 + trend + 1m reversed (all)": ({"mom_12_1": 3, "above_50_200dma": 2, "ret_1m_rev": 2}, False),
        "Near 52-week high": ({"high_52w_pct": 1}, False),
        "Uptrend + short pullback": ({"above_50_200dma": 2, "mom_12_1": 2, "ret_5d_pullback": 2}, False),
    }
    for f in ("ret_1m", "ret_3m", "rs_vs_spy", "mom_12_1", "above_50_200dma", "rsi_out_of_zone",
              "high_52w_pct", "ret_5d_pullback", "extension_50dma_low"):
        v[f"factor: {f}"] = ({f: 1}, False)
    return v


def history(weights: str | None = None, every: int = 5, holdout: float = 0.4,
            universe: str | None = None) -> dict:
    from . import research
    cfg = load_profile(weights)
    p = params(cfg)
    con = storage.connect(db_path())
    try:
        bars = _bars(con)
        runs = storage.run_dates(con)
        meta = storage.load_snapshot(con, runs[0])[1] if runs else pd.DataFrame()
    finally:
        con.close()
    C = bars["Close"]
    if "SPY" not in C.columns:
        raise SystemExit("SPY bars missing")
    P = price_panel(bars)
    P["ret_1m_rev"] = -P["ret_1m"]
    out = outcomes(bars["Open"], bars["High"], bars["Low"], C, p["gain"], p["stop"], p["days"])
    hit = out["hit"].where(out["matured"]).drop(columns=["SPY"], errors="ignore")   # finished windows only
    mode = research.universe_mode(cfg, universe)
    label = research.UNIVERSES.get(mode, mode)
    mask = None
    try:
        mask = research.membership_mask(mode, C.index, hit.columns)
    except Exception as e:
        log.warning("upswing: %s universe unavailable (%s) - using all tickers", mode, e)
        label += " (unavailable - all tickers used)"
    sectors = meta["sector"] if "sector" in meta else None
    ok_dates = hit.index[(P["mom_12_1"].notna().sum(axis=1) > 100) & out["matured"].any(axis=1)]
    dates = ok_dates[::every]
    if len(dates) < 20:
        raise SystemExit(f"only {len(dates)} usable dates - need 12+ months of bars before the test window")
    H = hit.loc[dates]
    if mask is not None:
        H = H.where(mask.reindex(index=dates, columns=H.columns).fillna(False).astype(bool))
    cut = dates[int(len(dates) * (1 - holdout))]
    step = max(1, p["days"] // every)                     # non-overlapping dates for the t-stat
    rows = []
    for name, (w, by_sector) in variants(cfg, P).items():
        X = _composite({k: v.loc[dates] for k, v in P.items() if k in w}, w, sectors if by_sector else None)
        X = X.where(H.notna())
        q = X.rank(axis=1, pct=True)
        top = H.where(q > 0.8).mean(axis=1)
        bot = H.where(q <= 0.2).mean(axis=1)
        base = H.where(X.notna()).mean(axis=1)
        r = {"name": name, "sector_ranked": by_sector, "weights": w}
        for lab, sel in (("train", dates < cut), ("test", dates >= cut)):
            t_, b_, base_ = top[sel], bot[sel], base[sel]
            diff = (t_ - base_).iloc[::step].dropna()
            tstat = diff.mean() / diff.std() * math.sqrt(len(diff)) if len(diff) > 2 and diff.std() > 0 else None
            r[lab] = {"top": float(t_.mean()), "bottom": float(b_.mean()), "base": float(base_.mean()),
                      "lift": float(t_.mean() / base_.mean()) if base_.mean() else None,
                      "t": None if tstat is None else float(tstat), "dates": int(sel.sum())}
        rows.append(r)
    rep = {"generated": datetime.now(timezone.utc).isoformat(timespec="seconds"), "upswing": p,
           "universe": label, "dates": len(dates), "first": str(dates[0].date()), "last": str(dates[-1].date()),
           "holdout_from": str(cut.date()), "rows": rows}
    path = db_path().parent / "upswing_history.json"
    path.write_text(json.dumps(rep, indent=1, default=_js))
    rep["_path"] = str(path)
    return rep


def verdict(r: dict) -> str:
    tr, te = r["train"], r["test"]
    if te["t"] is not None and te["t"] >= 2 and te["top"] > te["base"] and tr["top"] > tr["base"]:
        return "HOLDS UP"
    if te["top"] > te["base"] and tr["top"] > tr["base"]:
        return "weak +"
    if te["top"] < te["base"] and tr["top"] < tr["base"]:
        return "hurts"
    return "mixed"


def print_history(rep: dict) -> None:
    p = rep["upswing"]
    print(f"Momentum designs vs upswings (+{p['gain']:.0%} before -{p['stop']:.0%} within {p['days']}d)")
    print(f"{rep['universe']}; {rep['dates']} test dates {rep['first']} -> {rep['last']}; "
          f"held-out from {rep['holdout_from']}\n")
    print("Top 20% of each design: how often an upswing followed, vs the average stock (base).")
    print(f"  {'design':<40}{'train top':>10}{'base':>6}{'test top':>10}{'base':>6}{'lift':>6}{'t':>6}  verdict")
    for r in sorted(rep["rows"], key=lambda r: -(r["test"]["lift"] or 0)):
        tr, te = r["train"], r["test"]
        t = "  -" if te["t"] is None else f"{te['t']:+.1f}"
        print(f"  {r['name']:<40}{tr['top']:>10.0%}{tr['base']:>6.0%}{te['top']:>10.0%}{te['base']:>6.0%}"
              f"{(te['lift'] or 0):>6.2f}{t:>6}  {verdict(r)}")
    good = [r for r in rep["rows"] if verdict(r) == "HOLDS UP"]
    cur = next(r for r in rep["rows"] if r["name"] == "Current momentum pillar")
    print()
    if not good:
        print("No momentum design reliably beat the average stock on held-out dates (t >= 2).")
        print("Recommendation: cut the momentum pillar's weight rather than re-tune it; let the live")
        print("grade show which other pillars earn the weight.")
        return
    print("Held up on unseen dates (t >= 2, better than average in both halves): "
          + ", ".join(r["name"] for r in good))
    best = max(good, key=lambda r: r["test"]["lift"] or 0)
    print(f"Best: {best['name']} (held-out lift {best['test']['lift']:.2f}, t {best['test']['t']:+.1f};"
          f" current pillar lift {cur['test']['lift']:.2f}).")
    if (best["test"]["lift"] or 0) < 1.1:
        print("The lift is small (under 1.10x): worth a modest weight at most, not a rebuild.")
    print("To try it, set in weights/swing.yaml:")
    names = {"ret_1m_rev": "ret_1m", "ret_5d_pullback": "ret_5d", "extension_50dma_low": "extension_50dma"}
    print("  factors:\n    momentum:")
    for k, v in best["weights"].items():
        print(f"      {names.get(k, k)}: {v}")
    if "ret_1m_rev" in best["weights"]:
        print("  flip: [ret_1m]          # reward a weak last month instead of a strong one")
    if not best["sector_ranked"]:
        print("  normalize_by_pillar:\n    momentum: universe_percentile")


# ------------------------------------------------------------------ saved rankings ("as shown")

RANK_SCHEMA = """
CREATE TABLE IF NOT EXISTS rankings (
  asof TEXT, ticker TEXT, rank INTEGER, total REAL, weights_id TEXT, PRIMARY KEY (asof, ticker));
CREATE TABLE IF NOT EXISTS weights_used (id TEXT PRIMARY KEY, saved TEXT, config TEXT);
"""


def save_ranking(asof: str, weights: str | None = None) -> int:
    """Store tonight's ranking exactly as scored with tonight's weights, plus those weights.
    Lets you grade later what the dashboard actually showed, even after weights change."""
    import hashlib
    cfg = load_profile(weights)
    blob = json.dumps(cfg, sort_keys=True, default=str)
    wid = hashlib.sha1(blob.encode()).hexdigest()[:12]
    con = storage.connect(db_path())
    try:
        con.executescript(RANK_SCHEMA)
        raw, meta = storage.load_snapshot(con, asof)
        t, _ = score(raw, meta, cfg, explain=False)
        t = t[t["rank"].notna()]
        with con:
            con.execute("INSERT OR IGNORE INTO weights_used VALUES (?,?,?)",
                        (wid, datetime.now(timezone.utc).isoformat(timespec="seconds"), blob))
            con.execute("DELETE FROM rankings WHERE asof=?", (asof,))
            con.executemany("INSERT INTO rankings VALUES (?,?,?,?,?)",
                            [(asof, tk, int(r), float(s), wid) for tk, r, s in zip(t.index, t["rank"], t["total"])])
        return len(t)
    finally:
        con.close()


def saved_ranking(con, asof: str) -> pd.DataFrame | None:
    con.executescript(RANK_SCHEMA)
    df = pd.read_sql("SELECT ticker, rank, total, weights_id FROM rankings WHERE asof=?", con, params=(asof,))
    return df.set_index("ticker") if len(df) else None


def saved_dates(con) -> list[str]:
    con.executescript(RANK_SCHEMA)
    return [r[0] for r in con.execute("SELECT DISTINCT asof FROM rankings ORDER BY asof")]


# ------------------------------------------------------------------ one run, stock by stock

def one_date(bars: dict, asof: str, tickers, p: dict) -> pd.DataFrame:
    """Per ticker for one signal date: entry, status (up / stop / none / open), day it resolved,
    best gain inside the window so far, and return to the latest close. Same rule as outcomes()."""
    O, H, L, C = (bars[k] for k in ("Open", "High", "Low", "Close"))
    idx = C.index
    after = idx[idx > pd.Timestamp(asof)]
    cols = [t for t in tickers if t in C.columns]
    out = pd.DataFrame(index=pd.Index(tickers, name="ticker"))
    if len(after) == 0:
        out["status"] = "no bars yet"
        return out
    win = after[:p["days"]]
    entry = O.loc[after[0], cols].where(lambda s: s > 0)
    hi, lo = H.loc[win, cols], L.loc[win, cols]
    status = pd.Series("open", index=cols, dtype=object)
    day = pd.Series(np.nan, index=cols)
    for k, d in enumerate(win, start=1):
        undecided = status.eq("open")
        dn = (lo.loc[d] <= entry * (1 - p["stop"])) & undecided
        up = (hi.loc[d] >= entry * (1 + p["gain"])) & undecided & ~dn
        status[dn], day[dn] = "STOP", k
        status[up], day[up] = "UP", k
    if len(win) >= p["days"]:
        status[status.eq("open")] = "none"
    status[entry.isna()] = "no price"
    out["entry"] = entry
    out["status"] = status
    out["day"] = day
    out["best"] = hi.max() / entry - 1
    out["ret_now"] = C[cols].ffill().iloc[-1] / entry - 1
    out["days_in"] = len(win)
    return out


def date_report(asof: str, top: int = 50, weights: str | None = None, as_shown: bool = False) -> dict:
    cfg = load_profile(weights)
    p = params(cfg)
    con = storage.connect(db_path())
    try:
        runs = storage.run_dates(con)
        if asof not in runs:
            near = [d for d in sorted(runs) if d <= asof]
            if not near:
                raise SystemExit(f"no run on or before {asof}")
            asof = near[-1]
        src = "re-scored with today's weights"
        table = None
        if as_shown:
            table = saved_ranking(con, asof)
            if table is None:
                sd = saved_dates(con)
                raise SystemExit(f"no saved ranking for {asof}. Saved rankings start "
                                 f"{sd[0] if sd else 'with the next nightly run'}; drop --as-shown to re-score it.")
            src = f"as shown that night (weights {table['weights_id'].iloc[0]})"
        else:
            raw, meta = storage.load_snapshot(con, asof)
            t, _ = score(raw, meta, cfg, explain=False)
            table = t[t["rank"].notna()][["rank", "total"]]
        bars = _bars(con, (pd.Timestamp(asof) - pd.Timedelta(days=10)).strftime("%Y-%m-%d"))
    finally:
        con.close()
    table = table.sort_values("rank")
    res = one_date(bars, asof, list(table.index) + ["SPY"], p)
    allr = res.loc[table.index]
    picks = table.head(top).join(res)
    def mix(df):
        s = df["status"].value_counts()
        n = int(df["status"].isin(["UP", "STOP", "none", "open"]).sum())
        return {k: int(s.get(k, 0)) for k in ("UP", "STOP", "none", "open")} | {"n": n}
    spy = res.loc["SPY", "ret_now"] if "SPY" in res.index else np.nan
    return {"asof": asof, "source": src, "upswing": p, "top": top, "picks": picks,
            "mix_top": mix(picks), "mix_all": mix(allr), "mix_bottom": mix(table.tail(top).join(res)),
            "ret_top": float(picks["ret_now"].mean()), "ret_all": float(allr["ret_now"].mean()),
            "spy": float(spy) if pd.notna(spy) else None,
            "days_in": int(res["days_in"].max()) if "days_in" in res else 0}


def print_date(rep: dict) -> None:
    p = rep["upswing"]
    print(f"SwingRank {rep['asof']}, {rep['source']}")
    print(f"Upswing = +{p['gain']:.0%} before -{p['stop']:.0%} within {p['days']} trading days; "
          f"{rep['days_in']} of {p['days']} days have passed\n")
    print(f"{'#':>3} {'ticker':<7}{'score':>6} {'entry':>9}  {'result':<10}{'best':>7}{'now':>8}")
    for tk, r in rep["picks"].iterrows():
        res = r["status"] + (f" d{int(r['day'])}" if pd.notna(r.get("day")) else "")
        b = "" if pd.isna(r.get("best")) else f"{r['best']:+.1%}"
        n = "" if pd.isna(r.get("ret_now")) else f"{r['ret_now']:+.1%}"
        e = "" if pd.isna(r.get("entry")) else f"{r['entry']:9.2f}"
        print(f"{int(r['rank']):>3} {tk:<7}{r['total']:6.1f} {e:>9}  {res:<10}{b:>7}{n:>8}")
    def line(label, m, ret=None):
        n = m["n"] or 1
        s = (f"  {label:<14} up first {m['UP']:>4} ({m['UP'] / n:4.0%})   stopped {m['STOP']:>4} ({m['STOP'] / n:4.0%})"
             f"   neither {m['none']:>4}   still open {m['open']:>4}")
        print(s + ("" if ret is None else f"   avg return {ret:+.1%}"))
    print()
    line(f"Top {rep['top']}", rep["mix_top"], rep["ret_top"])
    line(f"Bottom {rep['top']}", rep["mix_bottom"])
    line("All ranked", rep["mix_all"], rep["ret_all"])
    if rep["spy"] is not None:
        print(f"  {'SPY':<14} return {rep['spy']:+.1%}")
    t, a = rep["mix_top"], rep["mix_all"]
    if t["n"] and a["n"]:
        print(f"\nThe ranking {'helped' if t['UP'] / t['n'] > a['UP'] / a['n'] else 'did not help'} on this date: "
              f"{t['UP'] / t['n']:.0%} of the top {rep['top']} went up first vs {a['UP'] / a['n']:.0%} of all ranked stocks.")
