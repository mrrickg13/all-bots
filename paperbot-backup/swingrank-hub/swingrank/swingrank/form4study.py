"""Does SwingRank help pick which Form 4 insider buys to copy?  (backtest)

Takes the event file from stock-copy's signal study (one row per insider-buy signal with
forward returns), looks up each stock's SwingRank score AS OF THE FILING DATE (the close
before the bot's next-open entry, so nothing from the future), and compares returns by
score bucket and by a few single conditions.

  python -m swingrank form4-study --events ~/bot-hub/stocks/stock-copy/data/events.csv
  python -m swingrank form4-study --events ... --horizon 42 --groups all --csv

Walk-forward: the first 60% of event dates are "train", the last 40% "held-out". A split
only counts if it works on BOTH, the held-out stretch above all.

Returns are excess vs SPY from the signal study (entry = next open). "w/ stop" applies the
bot's stop loss. Events overlap in time, so plain t-stats run hot; the by-month t (each
month's average counted once) is the more honest one.
"""
from __future__ import annotations

import bisect
import json
import logging
import math
from datetime import datetime, timezone
from pathlib import Path

import numpy as np
import pandas as pd

from . import buckets, signals, storage
from .config import db_path, load_profile
from .scoring import score

log = logging.getLogger(__name__)

TRADED = ("cluster", "big buy")
HORIZONS = (5, 10, 21, 42)
MAX_GAP_DAYS = 5          # filing date must be within this many calendar days of a scored day
TRAIN_FRAC = 0.6
KEEP_RAW = ("earnings_surprise", "days_since_earnings", "extension_50dma", "rsi_14",
            "insider_cluster_30d", "analyst_net_30d")


def out_file() -> Path:
    return db_path().parent / "form4_study.json"


# ------------------------------------------------------------------ events

def load_events(path: str | Path, groups: str = "traded") -> pd.DataFrame:
    ev = pd.read_csv(path, dtype={"ticker": str, "group": str, "filed": str, "entry_date": str})
    need = {"ticker", "group", "filed"}
    if not need <= set(ev.columns):
        raise ValueError(f"{path}: expected columns {sorted(need)} (stock-copy signal_study.py --csv)")
    if groups == "traded":
        ev = ev[ev["group"].isin(TRADED)]
    ev = ev.copy()
    ev["filed"] = pd.to_datetime(ev["filed"]).dt.strftime("%Y-%m-%d")
    for h in HORIZONS:
        r, x, s = str(h), f"x{h}", f"s{h}"
        for c in (r, x, s):
            ev[c] = pd.to_numeric(ev[c], errors="coerce") if c in ev.columns else np.nan
        # excess with the stop: stopped raw return minus SPY over the same window
        ev[f"xs{h}"] = ev[s] - (ev[r] - ev[x])
    return ev.reset_index(drop=True)


# ------------------------------------------------------------------ scores

def scores_for_dates(raw: pd.DataFrame, meta: pd.DataFrame, cfg: dict, dates: list[str]) -> dict[str, pd.DataFrame]:
    """asof -> annotated table for just the days the events need (whole cross-section scored,
    so percentiles are against everything SwingRank ranked that day)."""
    rcfg = {**cfg, "universe": {**(cfg.get("universe") or {}), "min_coverage": 0}}
    out = {}
    for i, d in enumerate(dates):
        r, m = raw.loc[d], meta.loc[d]
        t, _ = score(r, m, rcfg, explain=False)
        t = t.join(signals.compute(t, r, rcfg))
        t = buckets.annotate(t, cfg)
        keep = ["total", "pct", "bucket", "total_ex_sm", "pct_ex_sm", "bucket_ex_sm", "rank",
                "signals", "badges", *[c for c in t.columns if c.startswith("pillar_")]]
        extra = r.reindex(columns=[c for c in KEEP_RAW if c in r.columns])
        out[d] = t[keep].join(extra)
        if i and i % 50 == 0:
            log.info("form4-study: scored %d/%d days", i, len(dates))
    return out


def attach(ev: pd.DataFrame, panel_dates: list[str], scored_fn) -> pd.DataFrame:
    """Map each event to the last scored day on/before its filing date and pull its row."""
    asof = []
    for f in ev["filed"]:
        i = bisect.bisect_right(panel_dates, f) - 1
        if i < 0 or (pd.Timestamp(f) - pd.Timestamp(panel_dates[i])).days > MAX_GAP_DAYS:
            asof.append(None)
        else:
            asof.append(panel_dates[i])
    ev = ev.copy()
    ev["asof"] = asof
    need = sorted({d for d in asof if d})
    frames = scored_fn(need)
    rows = []
    for tk, d in zip(ev["ticker"], ev["asof"]):
        rec = {}
        if d and d in frames:
            f = frames[d]
            for c in buckets.norm_ticker(tk):
                if c in f.index:
                    rec = f.loc[c].to_dict()
                    rec["sr_ticker"] = c
                    break
        rows.append(rec)
    add = pd.DataFrame(rows, index=ev.index)
    ev = ev.join(add)
    if "bucket" not in ev:
        ev["bucket"] = np.nan
    ev["in_panel"] = ev["asof"].notna()
    for c in ("bucket", "bucket_ex_sm"):
        ev[c] = ev[c].where(ev[c].notna(), buckets.UNRANKED) if c in ev else buckets.UNRANKED
    return ev


# ------------------------------------------------------------------ stats

def _stats(x: pd.Series, months: pd.Series | None = None) -> dict:
    x = pd.to_numeric(x, errors="coerce").dropna()
    n = int(len(x))
    o = {"n": n, "mean": None, "median": None, "win": None, "t": None, "t_month": None}
    if not n:
        return o
    o.update(mean=float(x.mean()), median=float(x.median()), win=float((x > 0).mean()))
    if n > 2 and x.std() > 0:
        o["t"] = float(x.mean() / (x.std() / math.sqrt(n)))
    if months is not None:
        mm = x.groupby(months.reindex(x.index)).mean()
        if len(mm) >= 3 and mm.std() > 0:
            o["t_month"] = float(mm.mean() / (mm.std() / math.sqrt(len(mm))))
        o["months"] = int(len(mm))
    return o


def _edge(a: pd.Series, b: pd.Series) -> dict:
    a, b = pd.to_numeric(a, errors="coerce").dropna(), pd.to_numeric(b, errors="coerce").dropna()
    if len(a) < 3 or len(b) < 3:
        return {"diff": None, "t": None, "na": int(len(a)), "nb": int(len(b))}
    se = math.sqrt(a.var() / len(a) + b.var() / len(b))
    d = float(a.mean() - b.mean())
    return {"diff": d, "t": (d / se) if se > 0 else None, "na": int(len(a)), "nb": int(len(b))}


def _verdict(tr: dict, te: dict) -> str:
    if tr["diff"] is None or te["diff"] is None:
        return "too few events"
    if tr["diff"] > 0 and te["diff"] > 0 and (te["t"] or 0) >= 2:
        return "HOLDS on held-out"
    if tr["diff"] > 0 and te["diff"] > 0 and (te["t"] or 0) >= 1:
        return "promising, not proven"
    if tr["diff"] > 0 and te["diff"] <= 0:
        return "fails held-out"
    if tr["diff"] < 0 and te["diff"] < 0:     # the 'better' side is actually worse: a skip rule?
        return "WORSE on both - skip candidate" if (te["t"] or 0) <= -2 else "worse on both, not proven"
    return "no edge"


def _flag(cond: pd.Series, has: pd.Series, yes: str, no: str) -> pd.Series:
    out = pd.Series("no data", index=cond.index, dtype=object)
    out[has & cond.fillna(False)] = yes
    out[has & ~cond.fillna(False)] = no
    return out


def _num(ev, c):
    return pd.to_numeric(ev[c], errors="coerce") if c in ev else pd.Series(np.nan, index=ev.index)


def splits(ev: pd.DataFrame) -> list[tuple[str, str, pd.Series, list[str], tuple[str, str]]]:
    """(key, title, labels, display order, (better, worse) for the edge test)."""
    ranked = ev["bucket"] != buckets.UNRANKED
    mom, rev = _num(ev, "pillar_momentum"), _num(ev, "pillar_revisions")
    sur, dse = _num(ev, "earnings_surprise"), _num(ev, "days_since_earnings")
    ext, rsi = _num(ev, "extension_50dma"), _num(ev, "rsi_14")
    other_badges = ev.get("badges", pd.Series("", index=ev.index)).fillna("").astype(str).str.replace("I", "")
    out = [
        ("score", "SwingRank total score (that day's percentile)", ev["bucket"], buckets.ORDER,
         (buckets.TOP, buckets.BOTTOM)),
        ("score_ex_sm", "Score WITHOUT smart money (insider buying can't lift its own score)",
         ev["bucket_ex_sm"], buckets.ORDER, (buckets.TOP, buckets.BOTTOM)),
        ("momentum", "Momentum pillar", _flag(mom >= 50, ranked & mom.notna(), "momentum >= 50", "momentum < 50"),
         ["momentum >= 50", "momentum < 50", "no data"], ("momentum >= 50", "momentum < 50")),
        ("revisions", "Revisions pillar (estimates + earnings surprise)",
         _flag(rev >= 50, ranked & rev.notna(), "revisions >= 50", "revisions < 50"),
         ["revisions >= 50", "revisions < 50", "no data"], ("revisions >= 50", "revisions < 50")),
        ("fresh_beat", "Earnings beat in the last ~month",
         _flag((sur > 0) & (dse <= 21), ranked & dse.notna(), "beat, last 21 days", "no fresh beat"),
         ["beat, last 21 days", "no fresh beat", "no data"], ("beat, last 21 days", "no fresh beat")),
        ("trend", "Price vs 50-day average", _flag(ext > 0, ranked & ext.notna(), "above 50-day", "below 50-day"),
         ["above 50-day", "below 50-day", "no data"], ("above 50-day", "below 50-day")),
        ("oversold", "Deep oversold (RSI < 30 and 15%+ below 50-day)",
         _flag((rsi < 30) & (ext <= -0.15), ranked & rsi.notna() & ext.notna(), "deep oversold", "not oversold"),
         ["deep oversold", "not oversold", "no data"], ("deep oversold", "not oversold")),
        ("badges", "Other confluence badges (M/R/X/C, insider badge ignored)",
         _flag(other_badges.str.len() > 0, ranked, "1+ other badges", "none"),
         ["1+ other badges", "none", "no data"], ("1+ other badges", "none")),
    ]
    return out


def analyze(ev: pd.DataFrame, horizon: int = 21) -> dict:
    col, scol = f"x{horizon}", f"xs{horizon}"
    ev = ev[pd.to_numeric(ev[col], errors="coerce").notna() & ev["in_panel"]].copy()
    if ev.empty:
        raise LookupError(f"no events with a {horizon}-day return inside SwingRank's history")
    dates = sorted(ev["filed"])
    cut = dates[min(len(dates) - 1, int(len(dates) * TRAIN_FRAC))]
    ev["period"] = np.where(ev["filed"] < cut, "train", "held-out")
    months = ev["filed"].str[:7]
    res = {"horizon": horizon, "n": int(len(ev)), "cut": cut,
           "range": [dates[0], dates[-1]], "tickers": int(ev["ticker"].nunique()),
           "ranked_share": float((ev["bucket"] != buckets.UNRANKED).mean()),
           "all": {p: _stats(ev.loc[ev.period == p, col], months) for p in ("train", "held-out")},
           "splits": []}
    res["all"]["all"] = _stats(ev[col], months)
    for key, title, lab, order, (good, bad) in splits(ev):
        rows = []
        for g in order:
            m = lab == g
            if not m.any():
                continue
            rows.append({"label": g,
                         "all": _stats(ev.loc[m, col], months),
                         "stop": _stats(ev.loc[m, scol], months),
                         "train": _stats(ev.loc[m & (ev.period == "train"), col], months),
                         "test": _stats(ev.loc[m & (ev.period == "held-out"), col], months)})
        tr = _edge(ev.loc[(lab == good) & (ev.period == "train"), col], ev.loc[(lab == bad) & (ev.period == "train"), col])
        te = _edge(ev.loc[(lab == good) & (ev.period == "held-out"), col],
                   ev.loc[(lab == bad) & (ev.period == "held-out"), col])
        res["splits"].append({"key": key, "title": title, "rows": rows, "compare": [good, bad],
                              "edge_train": tr, "edge_test": te, "verdict": _verdict(tr, te)})
    by_h = {}
    for h in HORIZONS:
        c = f"x{h}"
        if c in ev:
            by_h[h] = {b: _stats(ev.loc[ev["bucket"] == b, c]) for b in buckets.ORDER}
    res["score_by_horizon"] = by_h
    return res


# ------------------------------------------------------------------ report

def _p(x):
    return "    -  " if x is None else f"{x * 100:+6.2f}%"


def _tt(x):
    return "   -" if x is None else f"{x:+4.1f}"


def render(res: dict, meta: dict) -> str:
    h = res["horizon"]
    L = [f"FORM 4 x SWINGRANK  -  {h}-day excess vs SPY, entry next open",
         f"events {res['n']} ({res['tickers']} tickers), {res['range'][0]} .. {res['range'][1]}  |  "
         f"held-out from {res['cut']}  |  universe {meta['universe']}  |  "
         f"in SwingRank's universe: {res['ranked_share']:.0%}",
         ""]
    a = res["all"]
    L.append(f"All Form 4 signals:  train {_p(a['train']['mean'])} (n={a['train']['n']})   "
             f"held-out {_p(a['held-out']['mean'])} (n={a['held-out']['n']})")
    for s in res["splits"]:
        L += ["", s["title"],
              f"  {'':<22}{'n':>5} {'mean':>8} {'median':>8} {'win':>5} {'t/mo':>5} {'w/ stop':>8} | "
              f"{'train':>8} {'held-out':>9} {'n':>4}"]
        for r in s["rows"]:
            al, st, tr, te = r["all"], r["stop"], r["train"], r["test"]
            win = "   -" if al["win"] is None else f"{al['win']:4.0%}"
            L.append(f"  {r['label']:<22}{al['n']:>5} {_p(al['mean'])} {_p(al['median'])} {win:>5} "
                     f"{_tt(al['t_month']):>5} {_p(st['mean'])} | {_p(tr['mean'])} {_p(te['mean']):>9} {te['n']:>4}")
        et, eh = s["edge_train"], s["edge_test"]
        L.append(f"  -> {s['compare'][0]} minus {s['compare'][1]}: train {_p(et['diff'])} (t {_tt(et['t'])}), "
                 f"held-out {_p(eh['diff'])} (t {_tt(eh['t'])})  [{s['verdict']}]")
    L += ["", "Score bucket across hold lengths (all events):",
          f"  {'':<10}" + "".join(f"{str(hh) + 'd':>9}" for hh in res["score_by_horizon"])]
    for b in buckets.ORDER:
        L.append(f"  {b:<10}" + "".join(f"{_p(res['score_by_horizon'][hh][b]['mean']):>9}"
                                        for hh in res["score_by_horizon"]))
    L += ["", "Read it: a split matters only if the better side wins on train AND held-out.",
          "t/mo = t-stat on monthly averages (honest with overlapping events). 2+ is the bar.",
          "Verdicts use the held-out t (event-level, so treat 2-3 as borderline, not proof)."]
    return "\n".join(L)


def run(events_path: str, horizon: int = 21, groups: str = "traded", universe: str | None = "all",
        weights: str | None = None, csv: bool = False) -> tuple[dict, str]:
    from .research import load_universe_panel
    cfg = load_profile(weights)
    ev = load_events(events_path, groups)
    if ev.empty:
        raise LookupError("no events in the file for those groups")
    con = storage.connect(db_path())
    try:
        bars = storage.load_bars(con, start=(pd.Timestamp(ev["filed"].min()) - pd.Timedelta(days=10)).strftime("%Y-%m-%d"))
        raw, meta, era, _ = load_universe_panel(con, bars, cfg, universe)
    finally:
        con.close()
    if raw.empty:
        raise LookupError("no SwingRank history — run `python -m swingrank backfill` first")
    panel_dates = sorted(raw.index.get_level_values(0).unique())
    ev = attach(ev, panel_dates, lambda ds: scores_for_dates(raw, meta, cfg, ds))
    res = analyze(ev, horizon)
    info = {"universe": (era.get("universe") or {}).get("mode", universe), "groups": groups,
            "events_file": str(events_path), "events_in_file": int(len(ev)),
            "outside_history": int((~ev["in_panel"]).sum())}
    text = render(res, info)
    if info["outside_history"]:
        text += (f"\n({info['outside_history']} events fell outside SwingRank's history "
                 f"{panel_dates[0]} .. {panel_dates[-1]} and were left out)")
    out = {"generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"), "meta": info, **res}
    out_file().write_text(json.dumps(out, default=lambda o: None if isinstance(o, float) and math.isnan(o) else str(o)))
    if csv:
        p = db_path().parent / "form4_study_events.csv"
        cols = ["ticker", "group", "filed", "asof", "sr_ticker", "bucket", "pct", "total", "bucket_ex_sm",
                "pct_ex_sm", "badges", *[c for c in ev.columns if c.startswith("pillar_")], *KEEP_RAW,
                *[f"x{h}" for h in HORIZONS], *[f"xs{h}" for h in HORIZONS]]
        ev.reindex(columns=cols).to_csv(p, index=False)
        text += f"\nper-event detail: {p}"
    return out, text
