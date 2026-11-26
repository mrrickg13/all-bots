"""Falling knife or bounce? Splitting deep-oversold events by what was known that day.

Every 'deep oversold' event (RSI < 30 and 15%+ below the 50-day, first day) gets ~a dozen
descriptors measured on the signal day: earnings news, analyst action, volume, how fast and how
deep the drop was, the longer trend, relative strength, whether its sector or the whole market
was falling with it, and gaps.

Outcomes (entry at the next open, 20 trading days):
  * excess  = return minus the average stock,
  * knife   = the low fell another 10%+ below the entry inside those 20 days (what stops you out).

Each descriptor's buckets are compared on the first 60% of history and again on the last 40%.
A split is only interesting if the SAME bucket is better in both halves.
"""
from __future__ import annotations

import json
import logging
from datetime import datetime, timezone

import numpy as np
import pandas as pd

from . import research, storage
from .config import db_path, load_profile
from .survivorship import features
from .trace import event_signals

log = logging.getLogger(__name__)

HISTORY_DAYS = 504
SPLIT = 0.6
H = 20
KNIFE = 0.10


def out_file():
    return db_path().parent / "knives.json"


def _recent(ev: pd.DataFrame, kinds: set[str], events: pd.DataFrame, days: int, idx: pd.DatetimeIndex) -> np.ndarray:
    """True where `ticker` had one of `kinds` in the `days` trading days up to and including the event."""
    e = ev[ev.kind.isin(kinds)]
    if e.empty:
        return np.zeros(len(events), bool)
    pos = idx.searchsorted(e.date.to_numpy())
    hits: dict[str, list[int]] = {}
    for p, t in zip(pos, e.ticker.to_numpy()):
        hits.setdefault(t, []).append(int(p))
    out = np.zeros(len(events), bool)
    for k, (i, t) in enumerate(zip(events.i.to_numpy(), events.ticker.to_numpy())):
        for p in hits.get(t, ()):
            if i - days < p <= i:
                out[k] = True
                break
    return out


def build_events(con, bars, mask, sectors: pd.Series) -> pd.DataFrame:
    C, O, L, V = bars["Close"], bars["Open"], bars["Low"], bars["Volume"]
    idx = C.index
    f = features(bars)
    state = (f["rsi"] < 30) & (f["ext50"] <= -0.15)
    first = state & ~state.shift(1, fill_value=False)
    if mask is not None:
        m = mask.reindex(index=idx, columns=C.columns).fillna(False).astype(bool)
        first &= m
        state_u = state & m
    else:
        state_u = state
    if "SPY" in first.columns:
        first["SPY"] = False
    r0 = max(0, len(idx) - HISTORY_DAYS - H)
    r1 = len(idx) - H
    first.iloc[:r0] = False
    first.iloc[r1:] = False
    s = first.stack()
    s = s[s]
    ev = pd.DataFrame({"date": s.index.get_level_values(0), "ticker": s.index.get_level_values(1)})
    if ev.empty:
        return ev
    ev["i"] = idx.get_indexer(ev.date)
    ev["j"] = C.columns.get_indexer(ev.ticker)
    i, j = ev.i.to_numpy(), ev.j.to_numpy()
    Cn, On, Ln, Vn = (x.to_numpy(dtype=float) for x in (C, O, L, V))

    # outcomes
    entry = On[i + 1, j]
    exit_ = Cn[i + H, j]
    low20 = np.array([np.nanmin(Ln[a + 1:a + 1 + H, b]) for a, b in zip(i, j)])
    bo, bc = research.benchmark(bars, mask)
    BO, BC = bo.reindex(idx).to_numpy(), bc.reindex(idx).to_numpy()
    ev["ret"] = exit_ / entry - 1
    ev["excess"] = ev["ret"] - (BC[i + H] / BO[i + 1] - 1)
    ev["knife"] = low20 <= entry * (1 - KNIFE)
    ev = ev[np.isfinite(ev["excess"])].copy()
    i, j = ev.i.to_numpy(), ev.j.to_numpy()

    # descriptors known on the signal day
    g = lambda frame: frame.to_numpy(dtype=float)[i, j]
    ev["rsi"] = g(f["rsi"])
    ev["ext50"] = g(f["ext50"])
    ev["ret5"] = g(f["ret5"])
    ev["rs"] = g(f["rs"])
    ev["vsurge"] = g(f["vsurge"])
    ma200 = C.rolling(200, min_periods=200).mean()
    ev["above200"] = g(C) > g(ma200)
    ev["off_high"] = 1 - g(C) / g(C.rolling(252, min_periods=200).max())
    vol60 = C.pct_change(fill_method=None).rolling(60, min_periods=40).std() * np.sqrt(252)
    ev["vol60"] = g(vol60)
    gap = O / C.shift(1) - 1
    ev["gap5"] = g(gap.rolling(5, min_periods=1).min())                 # worst opening gap in 5 days
    vavg5 = V.rolling(5).mean() / V.shift(5).rolling(50, min_periods=40).mean()
    ev["vol_trend5"] = g(vavg5)
    # breadth: share of the universe / the stock's sector oversold that day
    su = state_u.drop(columns=["SPY"], errors="ignore")
    ev["mkt_breadth"] = su.mean(axis=1).reindex(ev.date).to_numpy()
    sec = sectors.reindex(su.columns)
    sec_share = {s_: su.loc[:, (sec == s_).to_numpy()].mean(axis=1) for s_ in sec.dropna().unique()}
    ev["sector"] = sectors.reindex(ev.ticker).to_numpy()
    ev["sec_breadth"] = [sec_share[s_].iat[a] if isinstance(s_, str) and s_ in sec_share else np.nan
                         for s_, a in zip(ev.sector, i)]
    spy = C["SPY"]
    ev["spy_dd"] = (1 - spy / spy.rolling(252, min_periods=120).max()).reindex(ev.date).to_numpy()

    # news
    ev_df = event_signals(con, idx[r0 - 15].strftime("%Y-%m-%d"), idx[-1].strftime("%Y-%m-%d"))
    ev["earn_miss10"] = _recent(ev_df, {"earn_miss"}, ev, 10, idx)
    ev["earn_beat10"] = _recent(ev_df, {"earn_beat"}, ev, 10, idx)
    ev["earn_any10"] = _recent(ev_df, {"earnings"}, ev, 10, idx)
    ev["downgrade5"] = _recent(ev_df, {"analyst_down"}, ev, 5, idx)
    ev["upgrade5"] = _recent(ev_df, {"analyst_up"}, ev, 5, idx)
    ev["insider30"] = _recent(ev_df, {"insider_buy"}, ev, 30, idx)
    sched = pd.read_sql("SELECT ticker, signal_date FROM earnings", con)
    sched["sd"] = pd.to_datetime(sched.signal_date)
    ev = ev.sort_values("date", kind="mergesort").reset_index(drop=True)
    nxt = pd.merge_asof(ev, sched.sort_values("sd")[["ticker", "sd"]],
                        left_on="date", right_on="sd", by="ticker", direction="forward",
                        allow_exact_matches=False)
    dte = np.busday_count(nxt.date.values.astype("datetime64[D]"),
                          nxt.sd.fillna(pd.Timestamp("2100-01-01")).values.astype("datetime64[D]"))
    ev["earn_soon10"] = dte <= 10
    return ev


SPLITS = [
    # (key, label, function(ev) -> bucket labels)
    ("news", "News behind the drop", lambda e: np.select(
        [e.earn_miss10, e.earn_beat10, e.earn_any10, e.downgrade5],
        ["earnings miss", "earnings beat (sold anyway)", "earnings, in line", "analyst downgrade"], "no news")),
    ("earn_ahead", "Earnings in the next 10 days", lambda e: np.where(e.earn_soon10, "yes", "no")),
    ("depth", "How far below the 50-day", lambda e: pd.cut(e.ext50, [-9, -0.30, -0.20, 0],
                                                           labels=["30%+", "20–30%", "15–20%"]).astype(str)),
    ("rsi", "RSI", lambda e: np.where(e.rsi < 20, "< 20", "20–30")),
    ("speed", "Speed of the drop (last 5 days)", lambda e: pd.cut(e.ret5, [-9, -0.15, -0.07, 9],
                                                                  labels=["crash −15%+", "fast −7–15%", "slow"]).astype(str)),
    ("trend", "Longer trend", lambda e: np.where(e.above200, "still above 200-day", "below 200-day")),
    ("off_high", "Off its 52-week high", lambda e: pd.cut(e.off_high, [-1, 0.25, 0.45, 2],
                                                          labels=["< 25%", "25–45%", "45%+"]).astype(str)),
    ("rs", "Relative strength before", lambda e: pd.cut(e.rs, [0, 30, 70, 100],
                                                        labels=["laggard < 30", "middle", "leader ≥ 70"]).astype(str)),
    ("volume_day", "Volume on the signal day", lambda e: pd.cut(e.vsurge, [0, 1.0, 2.0, 1e9],
                                                                labels=["below avg", "1–2×", "2×+ (capitulation?)"]).astype(str)),
    ("volume_trend", "Volume trend (5d vs 50d)", lambda e: np.where(e.vol_trend5 >= 1.5, "rising 1.5×+", "normal")),
    ("gap", "Gapped down 5%+ in last 5 days", lambda e: np.where(e.gap5 <= -0.05, "yes (news gap)", "no")),
    ("sector", "Its sector oversold too", lambda e: np.where(e.sec_breadth >= 0.15, "sector-wide (15%+)", "mostly alone")),
    ("market", "Market", lambda e: np.select([e.spy_dd >= 0.10, e.mkt_breadth >= 0.08],
                                             ["stress (SPY 10%+ off high)", "broad selloff"], "calm")),
    ("volatility", "Usual volatility", lambda e: pd.cut(e.vol60, [0, 0.30, 0.50, 9],
                                                        labels=["low < 30%", "mid", "high 50%+"]).astype(str)),
    ("insider", "Insider buying in last 30 days", lambda e: np.where(e.insider30, "yes", "no")),
]


def _bucket_stats(e: pd.DataFrame) -> dict:
    if len(e) == 0:
        return {"n": 0}
    wk = e.groupby(e.date.dt.to_period("W")).excess.mean().to_numpy()
    t = float(wk.mean() / (wk.std(ddof=1) / np.sqrt(len(wk)))) if len(wk) >= 5 and wk.std(ddof=1) > 0 else None
    return {"n": int(len(e)), "excess": float(e.excess.mean()), "ret": float(e.ret.mean()),
            "knife": float(e.knife.mean()), "hit": float((e.excess > 0).mean()), "t_weekly": t}


def run(weights: str | None = None, universe: str | None = None) -> dict:
    cfg = load_profile(weights)
    con = storage.connect(db_path())
    try:
        end_all = pd.read_sql("SELECT MAX(date) AS d FROM bars", con)["d"].iloc[0]
        start = (pd.Timestamp(end_all) - pd.Timedelta(days=int((HISTORY_DAYS + 300) * 1.5))).strftime("%Y-%m-%d")
        bars = storage.load_bars(con, start)
        dates = storage.run_dates(con)
        sectors = storage.load_snapshot(con, dates[0])[1]["sector"] if dates else pd.Series(dtype=object)
        mode = research.universe_mode(cfg, universe)
        mask = None
        if mode != "all":
            try:
                mask = research.membership_mask(mode, bars["Close"].index, bars["Close"].columns)
            except Exception as e:
                log.warning("knives: %s universe unavailable (%s) — using all", mode, e)
                mode = "all"
        ev = build_events(con, bars, mask, sectors)
    finally:
        con.close()
    if ev.empty:
        raise LookupError("no oversold events in the history")
    cut = ev.date.iloc[int(len(ev) * SPLIT)]
    tr, te = ev[ev.date < cut], ev[ev.date >= cut]
    splits = []
    for key, label, fn in SPLITS:
        b_tr = pd.Series(fn(tr), index=tr.index).astype(str)
        b_te = pd.Series(fn(te), index=te.index).astype(str)
        names = [x for x in pd.unique(pd.concat([b_tr, b_te])) if x not in ("nan", "None")]
        rows = [{"bucket": b, "train": _bucket_stats(tr[b_tr == b]), "test": _bucket_stats(te[b_te == b])} for b in names]
        rows = [r for r in rows if r["train"]["n"] >= 15 and r["test"]["n"] >= 10]
        if len(rows) < 2:
            continue
        best_tr = max(rows, key=lambda r: r["train"]["excess"])
        worst_tr = min(rows, key=lambda r: r["train"]["excess"])
        gap_tr = best_tr["train"]["excess"] - worst_tr["train"]["excess"]
        gap_te = best_tr["test"]["excess"] - worst_tr["test"]["excess"]
        consistent = gap_te > 0.01 and best_tr["test"]["knife"] <= worst_tr["test"]["knife"] + 0.02
        splits.append({"key": key, "label": label, "rows": rows, "best": best_tr["bucket"],
                       "worst": worst_tr["bucket"], "gap_train": gap_tr, "gap_test": gap_te,
                       "consistent": bool(consistent)})
    splits.sort(key=lambda s: (not s["consistent"], -min(s["gap_train"], s["gap_test"])))
    out = research._clean({
        "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"), "universe": mode,
        "train": [str(tr.date.min().date()), str(tr.date.max().date())],
        "test": [str(te.date.min().date()), str(te.date.max().date())],
        "all": {"train": _bucket_stats(tr), "test": _bucket_stats(te)}, "splits": splits,
    })
    out_file().write_text(json.dumps(out))
    return out


def print_report(out: dict) -> None:
    pc = lambda x: "—" if x is None else f"{x:+.2%}"
    pp = lambda x: "—" if x is None else f"{x:.0%}"
    tt = lambda x: "—" if x is None else f"{x:+.1f}"
    a = out["all"]
    print(f"falling knife or bounce? · deep-oversold events · universe {out['universe']}")
    print(f"  in-sample {out['train'][0]} → {out['train'][1]}: n {a['train']['n']}, {pc(a['train']['excess'])} vs avg, "
          f"knife {pp(a['train']['knife'])}")
    print(f"  held-out  {out['test'][0]} → {out['test'][1]}: n {a['test']['n']}, {pc(a['test']['excess'])} vs avg, "
          f"knife {pp(a['test']['knife'])}")
    print("  knife = fell another 10%+ below the entry within 20 days.  ✓ = same bucket best in both halves "
          "(gap ≥ 1%, no worse on knives)\n")
    for s in out["splits"]:
        mark = "✓" if s["consistent"] else " "
        print(f"{mark} {s['label']}   (best − worst: {pc(s['gap_train'])} in-sample, {pc(s['gap_test'])} held-out)")
        print(f"    {'bucket':<30}{'n':>6}{'vs avg':>9}{'knife':>7}{'t/wk':>6}   {'n':>5}{'vs avg':>9}{'knife':>7}{'t/wk':>6}")
        for r in s["rows"]:
            x, y = r["train"], r["test"]
            tag = " ←best" if r["bucket"] == s["best"] else (" ←worst" if r["bucket"] == s["worst"] else "")
            print(f"    {r['bucket'][:30]:<30}{x['n']:>6}{pc(x['excess']):>9}{pp(x['knife']):>7}{tt(x['t_weekly']):>6}"
                  f"   {y['n']:>5}{pc(y['excess']):>9}{pp(y['knife']):>7}{tt(y['t_weekly']):>6}{tag}")
        print()
    good = [s for s in out["splits"] if s["consistent"]]
    if good:
        print("held up in both halves: " + "; ".join(f"{s['label']}: prefer '{s['best']}', avoid '{s['worst']}'"
                                                    for s in good))
    else:
        print("no split held up in both halves.")
