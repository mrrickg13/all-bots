"""Strategy lab: test many entry x exit x market-regime combinations, choose on the first 60% of
history and check on the last 40% that the search never saw (walk-forward).

Why the split: with dozens of combos, the best in-sample result is partly luck. A rule only
earns trust if it still beats SPY on the held-out stretch.
"""
from __future__ import annotations

import copy
import itertools
import json
import logging
import math
from datetime import datetime, timezone

import numpy as np
import pandas as pd
import yaml

from . import paper, research, storage
from .config import db_path, load_profile

log = logging.getLogger(__name__)

ENTRIES = {
    "chase_top10": ("Top 10 (chase)", {"max_rank": 10}),
    "not_extended": ("Top 25, 0–8% above 50-day", {"max_rank": 25, "filters": {"extension_50dma": {"min": 0, "max": 0.08}}}),
    "pullback": ("Top 25 uptrend, 5-day dip ≥ 3%", {"max_rank": 25, "filters": {"above_50_200dma": {"min": 3}, "ret_5d": {"max": -0.03}}}),
    "tight_high": ("Top 50, tight + near 52w high", {"max_rank": 50, "filters": {"vol_contraction": {"max": 0.6}, "high_52w_pct": {"min": 0.95}}}),
    "vol_breakout": ("Top 100, new high on 1.8× volume", {"max_rank": 100, "filters": {"high_52w_pct": {"min": 0.995}, "volume_surge": {"min": 1.8}}}),
    "rsi_zone": ("Top 25, RSI 50–70", {"max_rank": 25, "filters": {"rsi_14": {"min": 50, "max": 70}}}),
    "pead": ("Earnings beat ≥ 5%, within 3 days", {"max_rank": 1500, "filters": {"earnings_surprise": {"min": 0.05}, "days_since_earnings": {"max": 3}}}),
    "pead_leader": ("Top 100 + earnings beat ≥ 5%, within 3 days", {"max_rank": 100, "filters": {"earnings_surprise": {"min": 0.05}, "days_since_earnings": {"max": 3}}}),
    "insider_cluster": ("2+ insiders buying (30 days)", {"max_rank": 1500, "filters": {"insider_cluster_30d": {"min": 2}}}),
    "insider_leader": ("Top 100 + insider buying", {"max_rank": 100, "filters": {"insider_cluster_30d": {"min": 1}}}),
    # candidates from the first full research run
    "signals2": ("Top 25 with 2+ signals", {"max_rank": 25, "min_signals": 2}),
    "insider3": ("3+ insiders buying (30 days)", {"max_rank": 1500, "filters": {"insider_cluster_30d": {"min": 3}}}),
    "big_beat": ("Earnings beat ≥ 15%, within 3 days", {"max_rank": 1500, "filters": {"earnings_surprise": {"min": 0.15}, "days_since_earnings": {"max": 3}}}),
    # mean reversion (the RHI / LQDA / RH kind of move)
    "oversold": ("Deep oversold: RSI < 30, 15%+ below 50-day", {"max_rank": 1500, "filters": {"rsi_14": {"max": 30}, "extension_50dma": {"max": -0.15}}}),
    "reversal": ("Reversal: below 50-day, +8% in 5 days on 2× volume", {"max_rank": 1500, "filters": {"extension_50dma": {"max": -0.03}, "ret_5d": {"min": 0.08}, "volume_surge": {"min": 2.0}}}),
    "oversold_v2": ("Oversold, most oversold first, ≤ 2 buys/day", {"max_rank": 1500, "sort_by": "extension_50dma",
                    "sort_ascending": True, "max_new_per_day": 2,
                    "filters": {"rsi_14": {"max": 30}, "extension_50dma": {"max": -0.15}}}),
    "oversold_clean": ("Deep oversold, no earnings within 10 days", {"max_rank": 1500, "avoid_earnings": 10, "filters": {"rsi_14": {"max": 30}, "extension_50dma": {"max": -0.15}}}),
    # O'Neil / CAN SLIM (How to Make Money in Stocks)
    "base_breakout": ("N+L+S: base breakout ≤ 5% past pivot, RS ≥ 80, 1.5× volume", {"max_rank": 1500, "filters": {
        "pivot_dist": {"min": 0, "max": 0.05}, "base_weeks": {"min": 6}, "base_depth": {"max": 0.35},
        "prior_uptrend": {"min": 0.30}, "rs_rating": {"min": 80}, "volume_surge": {"min": 1.5}}}),
    "canslim": ("CAN SLIM: breakout + quarterly EPS ≥ +25%", {"max_rank": 1500, "filters": {
        "pivot_dist": {"min": 0, "max": 0.05}, "base_weeks": {"min": 6}, "base_depth": {"max": 0.35},
        "prior_uptrend": {"min": 0.30}, "rs_rating": {"min": 80}, "volume_surge": {"min": 1.5},
        "eps_q_yoy": {"min": 0.25}}}),
    "rs_leader_near_high": ("RS ≥ 90, within 5% of pivot, EPS ≥ +20%", {"max_rank": 1500, "filters": {
        "rs_rating": {"min": 90}, "pivot_dist": {"min": -0.05, "max": 0.05}, "eps_q_yoy": {"min": 0.20}}}),
    # analyst actions
    "analyst_up": ("Net 2+ analyst upgrades / target raises (30d)", {"max_rank": 1500, "filters": {"analyst_net_30d": {"min": 2}}}),
    "analyst_leader": ("Top 100 + net 2+ analyst upgrades", {"max_rank": 100, "filters": {"analyst_net_30d": {"min": 2}}}),
}
EXITS = {
    "rank50": ("Rank > 50 or −8% stop", {"rank_above": 50, "stop": 0.08}),
    "trail10": ("10% trailing stop", {"trail": 0.10, "max_days": 60}),
    "trail15": ("15% trailing stop", {"trail": 0.15, "max_days": 90}),
    "t20s7": ("+20% target / −7% stop", {"target": 0.20, "stop": 0.07, "max_days": 40}),
    "oneil": ("O'Neil: −8% stop, +20% target (hold 8 wks if fast), lock at +15%, RS < 70 out", {
        "stop": 0.08, "target": 0.20, "fast_hold": {"within": 15, "hold": 40},
        "lock": {"after": 0.15, "at": -0.03}, "min_rs": 70, "climax": 0.30, "max_ext_200": 0.70,
        "stall": {"days": 65, "min_gain": 0.05}, "max_days": 120}),
    "hold27": ("Hold 27 days (oversold peak), −15% stop", {"max_days": 27, "stop": 0.15}),
    "hold27_nostop": ("Hold 27 days, no stop", {"max_days": 27}),
    "trail15_earn": ("15% trailing stop, sell 2 days before earnings", {"trail": 0.15, "max_days": 90, "exit_before_earnings": 2}),
}
REGIMES = {
    "always": ("Always on", None, False),
    "spy200": ("Buy only if SPY > 200-day", 200, False),
    "spy50x": ("SPY > 50-day; exit all below", 50, True),
    "stress": ("Buy only while SPY is 10%+ off its high", "stress", False),
    "mrule": ("O'Neil M: buy after follow-through; exit all in correction", "ftd", True),
}
SPLIT = 0.6


def lab_file():
    return db_path().parent / "lab.json"


def _seg(eq: pd.Series, spy: pd.Series, trades: list[dict], a, b, ew: pd.Series | None = None) -> dict:
    e = eq[(eq.index >= a) & (eq.index <= b)].dropna()
    if len(e) < 5:
        return {}
    s = spy.reindex(e.index).ffill()
    w = ew.reindex(e.index).ffill() if ew is not None else None
    yrs = max((e.index[-1] - e.index[0]).days / 365.25, 1e-9)
    ret = e.iloc[-1] / e.iloc[0] - 1
    sret = s.iloc[-1] / s.iloc[0] - 1
    dd = float((e / e.cummax() - 1).min())
    sdd = float((s / s.cummax() - 1).min())
    tr = [t for t in trades if a.strftime("%Y-%m-%d") <= t["exit_date"] <= b.strftime("%Y-%m-%d")]
    wins = [t for t in tr if t["ret"] > 0]
    cagr = (1 + ret) ** (1 / yrs) - 1
    wret = float(w.iloc[-1] / w.iloc[0] - 1) if w is not None and w.notna().all() else None
    return {"ret": float(ret), "spy": float(sret), "excess_spy": float(ret - sret),
            "ew": wret, "excess": float(ret - wret) if wret is not None else float(ret - sret),
            "max_dd": dd, "spy_dd": sdd,
            "cagr": float(cagr), "mar": float(cagr / max(abs(dd), 0.05)), "trades": len(tr),
            "win": (len(wins) / len(tr)) if tr else None,
            "avg_win": float(np.mean([t["ret"] for t in wins])) if wins else None,
            "avg_loss": float(np.mean([t["ret"] for t in tr if t["ret"] <= 0])) if len(tr) > len(wins) else None}


def _clean(o):
    if isinstance(o, dict):
        return {k: _clean(v) for k, v in o.items()}
    if isinstance(o, list):
        return [_clean(v) for v in o]
    if isinstance(o, float):
        return None if not math.isfinite(o) else o
    return o


def _pick(table: dict, keys: str | None) -> dict:
    if not keys:
        return table
    want = [k.strip() for k in keys.split(",") if k.strip()]
    bad = [k for k in want if k not in table]
    if bad:
        raise LookupError(f"unknown: {', '.join(bad)}. Choose from: {', '.join(table)}")
    return {k: table[k] for k in want}


def run(weights: str | None = None, max_positions: int = 10, entries: str | None = None,
        exits: str | None = None, regimes: str | None = None, universe: str | None = None) -> dict:
    E, X, R = _pick(ENTRIES, entries), _pick(EXITS, exits), _pick(REGIMES, regimes)
    cfg = load_profile(weights)
    con = storage.connect(db_path())
    try:
        bars = storage.load_bars(con)
        if bars["Close"].empty:
            raise LookupError("need backfill + research first")
        raw, meta, era, ew_pair = research.load_universe_panel(con, bars, cfg, universe)
    finally:
        con.close()
    if raw.empty:
        raise LookupError("need backfill + research first")
    scored = research.scored_panel(raw, meta, cfg, era)
    cols0 = next(iter(scored.values())).columns
    if "high_52w_pct" not in cols0:
        raise LookupError("setup features missing — run `python -m swingrank backfill --from-db` first")
    if "rs_rating" not in cols0:
        log.warning("lab: CAN SLIM price factors missing — run `python -m swingrank backfill --from-db` "
                    "or the CAN SLIM entries will show no data")
    days = sorted(pd.Timestamp(d) for d in scored)
    a, split, b = days[0], days[int(len(days) * SPLIT)], days[-1]
    spy = bars["Close"]["SPY"]
    ew = ew_pair[1]
    cands = []
    combos = list(itertools.product(E.items(), X.items(), R.items()))
    for n, ((ek, (el, ent)), (xk, (xl, ex)), (rk, (rl, sma, rexit))) in enumerate(combos, 1):
        strat = {"label": f"{el} · {xl} · {rl}", "entry": ent, "exit": ex, "max_positions": max_positions,
                 "slippage": 0.001, "start_capital": 100000, "regime": sma, "regime_exit": rexit}
        res = paper.simulate(strat, scored, bars)
        eq = res.equity
        cands.append({"id": f"{ek}.{xk}.{rk}", "entry": ek, "exit": xk, "regime": rk, "label": strat["label"],
                      "rules": {"entry": ent, "exit": ex, "regime": sma, "regime_exit": rexit},
                      "is": _seg(eq, spy, res.trades, a, split, ew), "oos": _seg(eq, spy, res.trades, split, b, ew),
                      "full": _seg(eq, spy, res.trades, a, b, ew)})
        if n % 12 == 0:
            log.info("lab: %d/%d combos", n, len(combos))

    def key_is(c):
        s = c["is"]
        return s.get("excess", -9) / max(abs(s.get("max_dd") or 0.05), 0.05) if s and s.get("trades", 0) >= 10 else -99

    ranked = sorted(cands, key=key_is, reverse=True)
    top = ranked[:12]
    holds = [c for c in top if c["oos"] and c["oos"].get("excess", -1) > 0 and c["oos"].get("trades", 0) >= 5]

    def family(field, names):
        out = {}
        for k, (label, *_) in names.items():
            grp = [c for c in cands if c[field] == k and c["is"] and c["oos"]
                   and (c["full"] or {}).get("trades", 0) >= 10]          # combos that never traded = no data
            if not grp:
                out[k] = {"label": label, "is_excess": None, "oos_excess": None, "oos_dd": None, "no_data": True}
            else:
                out[k] = {"label": label,
                          "is_excess": float(np.median([c["is"]["excess"] for c in grp])),
                          "oos_excess": float(np.median([c["oos"]["excess"] for c in grp])),
                          "oos_dd": float(np.median([c["oos"]["max_dd"] for c in grp]))}
        return out

    snippets = {}
    for c in holds[:3]:
        r = c["rules"]
        body = copy.deepcopy({"label": c["label"], "entry": r["entry"], "exit": r["exit"]})   # no YAML anchors
        if r["regime"]:
            body["regime"] = r["regime"]
            if r["regime_exit"]:
                body["regime_exit"] = True
        snippets[f"lab_{c['id'].replace('.', '_')}"] = body
    bench = {k: {"spy": _seg(spy * 0 + spy, spy, [], x, y), "ew": float(ew.loc[x:y].iloc[-1] / ew.loc[x:y].iloc[0] - 1)}
             for k, (x, y) in (("in_sample", (a, split)), ("out_of_sample", (split, b)))}
    out = _clean({
        "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "benchmarks": {k: {"spy": v["spy"].get("ret"), "ew": v["ew"]} for k, v in bench.items()},
        "periods": {"in_sample": [a.strftime("%Y-%m-%d"), split.strftime("%Y-%m-%d")],
                    "out_of_sample": [split.strftime("%Y-%m-%d"), b.strftime("%Y-%m-%d")]},
        "n_combos": len(cands), "top": top, "holds_up": [c["id"] for c in holds],
        "universe": era.get("universe"),
        "by_entry": family("entry", E), "by_exit": family("exit", X), "by_regime": family("regime", R),
        "yaml": "\n".join("  " + ln for ln in yaml.safe_dump(snippets, sort_keys=False, allow_unicode=True,
                                                             default_flow_style=None).splitlines()) if snippets else "",
    })
    lab_file().write_text(json.dumps(out))
    log.info("lab: wrote %s", lab_file())
    return out


def load() -> dict | None:
    try:
        return json.loads(lab_file().read_text())
    except (OSError, ValueError):
        return None
