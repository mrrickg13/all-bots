"""Paper portfolios: simulate entry/exit rule sets day by day over saved history.

Signals from day D's ranking execute at day D+1's open. Stops, trailing stops and targets
are checked against each day's low/high; a gap through the level fills at the open.
"""
from __future__ import annotations

import math
from dataclasses import dataclass, field
from pathlib import Path

import numpy as np
import pandas as pd
import yaml

from .config import ROOT

STRATEGIES_FILE = ROOT / "weights" / "strategies.yaml"


def load_strategies(path: Path | None = None) -> dict:
    data = yaml.safe_load(Path(path or STRATEGIES_FILE).read_text()) or {}
    d = data.get("defaults") or {}
    out = {}
    for name, s in (data.get("strategies") or {}).items():
        s = s or {}
        out[name] = {
            "label": s.get("label", name),
            "entry": s.get("entry") or {},
            "exit": s.get("exit") or {},
            "max_positions": int(s.get("max_positions", d.get("max_positions", 10))),
            "regime": s.get("regime", d.get("regime")),            # SPY SMA days; no new buys below it
            "regime_exit": bool(s.get("regime_exit", d.get("regime_exit", False))),
            "slippage": float(s.get("slippage", d.get("slippage", 0.001))),
            "start_capital": float(s.get("start_capital", d.get("start_capital", 100000))),
        }
    return out


@dataclass
class Pos:
    ticker: str
    entry_date: pd.Timestamp
    entry_px: float
    shares: float
    high_water: float
    days: int = 0
    fast: bool = False       # hit the profit target within fast_hold.within days (O'Neil 8-week rule)
    locked: bool = False     # gained enough that the stop moved up near the entry


@dataclass
class Result:
    equity: pd.Series
    trades: list = field(default_factory=list)
    open_positions: list = field(default_factory=list)
    actions: dict = field(default_factory=dict)


def _entry_ok(row, rule: dict) -> bool:
    rank = row.get("rank")
    if rule.get("max_rank") is not None and not (pd.notna(rank) and rank <= rule["max_rank"]):
        return False
    if rule.get("min_score") is not None and not (pd.notna(row.get("total")) and row["total"] >= rule["min_score"]):
        return False
    if rule.get("min_signals") is not None and not (row.get("signals", 0) >= rule["min_signals"]):
        return False
    b = str(row.get("badges") or "")
    if rule.get("need") and not all(ch in b for ch in str(rule["need"]).upper()):
        return False
    if rule.get("any_of") and not any(ch in b for ch in str(rule["any_of"]).upper()):
        return False
    return True


def _entry_mask(df: pd.DataFrame, rule: dict) -> pd.Series:
    """Vectorized version of _entry_ok for a whole day's table."""
    m = pd.Series(True, index=df.index)
    if rule.get("max_rank") is not None:
        m &= df["rank"].le(rule["max_rank"]).fillna(False)
    if rule.get("min_score") is not None:
        m &= df["total"].ge(rule["min_score"]).fillna(False)
    if rule.get("min_signals") is not None:
        m &= df["signals"].fillna(0).ge(rule["min_signals"])
    for col, cond in (rule.get("filters") or {}).items():
        v = df[col].astype(float) if col in df.columns else pd.Series(float("nan"), index=df.index)
        if isinstance(cond, dict):
            if cond.get("min") is not None:
                m &= v.ge(cond["min"]).fillna(False)
            if cond.get("max") is not None:
                m &= v.le(cond["max"]).fillna(False)
    if rule.get("avoid_earnings") is not None and "days_to_earnings" in df.columns:
        # skip names reporting within N business days; unknown date passes
        m &= ~df["days_to_earnings"].astype(float).le(rule["avoid_earnings"]).fillna(False)
    b = df["badges"].fillna("").astype(str)
    for ch in str(rule.get("need") or "").upper():
        m &= b.str.contains(ch, regex=False)
    if rule.get("any_of"):
        anym = pd.Series(False, index=df.index)
        for ch in str(rule["any_of"]).upper():
            anym |= b.str.contains(ch, regex=False)
        m &= anym
    return m


def _signal_exit(pos: Pos, row, rule: dict, ret_now: float | None = None,
                 run_15d: float | None = None) -> str | None:
    if rule.get("max_days") is not None and pos.days >= rule["max_days"]:
        return "time"
    fh = rule.get("fast_hold")
    if fh and pos.fast and pos.days >= int(fh.get("hold", 40)):
        return "8wk"
    g = lambda k: None if row is None else row.get(k)
    def num(x):
        return x is not None and pd.notna(x)
    if rule.get("min_rs") is not None and num(g("rs_rating")) and g("rs_rating") < rule["min_rs"]:
        return "rs"
    if rule.get("max_ext_200") is not None and num(g("ext_200dma")) and g("ext_200dma") >= rule["max_ext_200"]:
        return "ext200"
    if rule.get("break_50dma") and num(g("extension_50dma")) and g("extension_50dma") < 0 \
            and num(g("volume_surge")) and g("volume_surge") >= float(rule["break_50dma"]):
        return "50dma"
    if rule.get("climax") is not None and run_15d is not None and run_15d >= rule["climax"]:
        return "climax"
    st = rule.get("stall")
    if st and ret_now is not None and pos.days >= int(st.get("days", 65)) and ret_now < float(st.get("min_gain", 0.05)):
        return "stall"
    if rule.get("rank_above") is not None:
        rank = None if row is None else row.get("rank")
        if rank is None or pd.isna(rank) or rank > rule["rank_above"]:
            return "rank"
    if rule.get("exit_before_earnings") is not None and row is not None:
        dte = row.get("days_to_earnings")
        if dte is not None and pd.notna(dte) and dte <= rule["exit_before_earnings"]:
            return "earnings"
    return None


def simulate(strategy: dict, panel: dict[str, pd.DataFrame], bars: dict[str, pd.DataFrame],
             start: str | None = None) -> Result:
    """panel: asof (YYYY-MM-DD) -> ticker-indexed frame with rank, total, signals, badges."""
    O, H, L, C = bars["Open"], bars["High"], bars["Low"], bars["Close"]
    cols = set(C.columns)
    ci = {c: j for j, c in enumerate(C.columns)}
    di = {d: i for i, d in enumerate(C.index)}
    On, Hn, Ln = (x.reindex(columns=C.columns).to_numpy(dtype=float) for x in (O, H, L))
    Cfn = C.ffill().to_numpy(dtype=float)
    risk_on = None
    reg = strategy.get("regime")
    if reg and "SPY" in C.columns:
        spy = C["SPY"]
        if str(reg) == "stress":                  # buy only while SPY is 10%+ below its 52-week high
            dd = 1 - spy / spy.rolling(252, min_periods=120).max()
            risk_on = dd >= 0.10
        elif str(reg).startswith("ftd"):            # O'Neil market direction (distribution / follow-through)
            from . import market
            V = bars.get("Volume")
            if V is not None and "SPY" in V.columns:
                risk_on = market.risk_on(spy, V["SPY"], allow_pressure=(reg != "ftd_strict"))
                risk_on = risk_on.reindex(C.index).ffill().fillna(True)
        else:
            risk_on = (spy > spy.rolling(int(reg), min_periods=int(reg)).mean())
    dates = [d for d in C.index if (start is None or d >= pd.Timestamp(start))]
    panel_days = {pd.Timestamp(k): v for k, v in panel.items()}
    first_signal = min(panel_days) if panel_days else None
    dates = [d for d in dates if first_signal is not None and d >= first_signal]
    ent, ex = strategy["entry"], strategy["exit"]
    slip, maxpos = strategy["slippage"], strategy["max_positions"]
    cash = strategy["start_capital"]
    pos: dict[str, Pos] = {}
    pend_exit: dict[str, str] = {}
    pend_entry: list[str] = []
    trades, equity = [], {}

    def close_pos(t, px, d, why):
        nonlocal cash
        p = pos.pop(t)
        fill = px * (1 - slip)
        cash += p.shares * fill
        trades.append({"ticker": t, "entry_date": p.entry_date.strftime("%Y-%m-%d"),
                       "exit_date": d.strftime("%Y-%m-%d"), "entry_px": round(p.entry_px, 4),
                       "exit_px": round(fill, 4), "ret": fill / p.entry_px - 1,
                       "days": p.days, "reason": why})

    for d in dates:
        i = di[d]
        # 1) morning: execute yesterday evening's orders at the open
        for t, why in list(pend_exit.items()):
            if t in pos and not np.isnan(On[i, ci[t]]):
                close_pos(t, On[i, ci[t]], d, why)
                pend_exit.pop(t, None)
        if pend_entry:
            eq_prev = next(reversed(equity.values())) if equity else strategy["start_capital"]
            for t in pend_entry:
                if len(pos) >= maxpos or t in pos or t not in cols:
                    continue
                op = On[i, ci[t]]
                if np.isnan(op) or op <= 0:
                    continue
                fill = op * (1 + slip)
                budget = min(eq_prev / maxpos, cash)
                if budget < fill:
                    continue
                sh = budget / fill
                cash -= sh * fill
                pos[t] = Pos(t, d, fill, sh, high_water=fill)
            pend_entry = []

        # 2) intraday: stops, trailing stops, targets
        for t in list(pos):
            p = pos[t]
            j = ci[t]
            op, lo, hi = On[i, j], Ln[i, j], Hn[i, j]
            if np.isnan(lo) or np.isnan(hi):
                continue
            levels = []
            if ex.get("stop") is not None:
                levels.append(("stop", p.entry_px * (1 - ex["stop"])))
            if p.locked:
                levels.append(("lock", p.entry_px * (1 + float(ex["lock"].get("at", -0.03)))))
            if ex.get("trail") is not None:
                levels.append(("trail", p.high_water * (1 - ex["trail"])))
            hit = None
            for why, lvl in sorted(levels, key=lambda x: -x[1]):      # highest (first touched) level
                if lo <= lvl:
                    hit = (why, min(op, lvl) if not np.isnan(op) else lvl)
                    break
            if hit is None and ex.get("target") is not None:
                tgt = p.entry_px * (1 + ex["target"])
                fh = ex.get("fast_hold")
                if hi >= tgt:
                    if fh and (p.fast or p.days < int(fh.get("within", 15))):
                        p.fast = True              # +20% in < 3 weeks: hold for 8 weeks instead
                    else:
                        hit = ("target", max(op, tgt) if not np.isnan(op) else tgt)
            if hit:
                close_pos(t, hit[1], d, hit[0])
                pend_exit.pop(t, None)

        # 3) close: update trailing high, days held, mark to market
        for p in pos.values():
            hi = Hn[i, ci[p.ticker]]
            if not np.isnan(hi):
                p.high_water = max(p.high_water, hi)
            lk = ex.get("lock")
            if lk and not p.locked and p.high_water >= p.entry_px * (1 + float(lk.get("after", 0.15))):
                p.locked = True
            p.days += 1
        mtm = 0.0
        for p in pos.values():
            c = Cfn[i, ci[p.ticker]]
            mtm += p.shares * (c if not np.isnan(c) else p.entry_px)
        equity[d] = cash + mtm

        # 4) evening: tonight's ranking -> orders for tomorrow's open
        today = panel_days.get(d)
        if today is None:
            continue
        on = True if risk_on is None else bool(risk_on.get(d, True))
        if not on and strategy.get("regime_exit"):
            for t in pos:
                pend_exit.setdefault(t, "regime")
        for t, p in pos.items():
            row = today.loc[t].to_dict() if t in today.index else None
            j = ci[t]
            cnow = Cfn[i, j]
            ret_now = cnow / p.entry_px - 1 if not np.isnan(cnow) else None
            run15 = (cnow / Cfn[i - 15, j] - 1) if i >= 15 and not np.isnan(cnow) and Cfn[i - 15, j] > 0 else None
            why = _signal_exit(p, row, ex, ret_now, run15)
            if why:
                pend_exit[t] = why
        slots = maxpos - (len(pos) - len(pend_exit))
        pend_entry = []
        if ent.get("max_new_per_day") is not None:
            slots = min(slots, int(ent["max_new_per_day"]))      # one crash can't fill every slot at once
        if slots > 0 and on:
            col = ent.get("sort_by", "total")
            cand = today[_entry_mask(today, ent)]
            if col not in cand.columns:
                col = "total"
            ok = cand.sort_values(col, ascending=bool(ent.get("sort_ascending", col != "total"))).index
            pend_entry = [t for t in ok if t not in pos and t != "SPY" and t in cols][:slots]

    eq = pd.Series(equity, dtype=float)
    last = dates[-1] if dates else None
    open_pos = []
    for p in pos.values():
        c = Cfn[di[last], ci[p.ticker]] if last is not None else np.nan
        px = float(c) if pd.notna(c) else p.entry_px
        open_pos.append({"ticker": p.ticker, "entry_date": p.entry_date.strftime("%Y-%m-%d"),
                         "entry_px": round(p.entry_px, 2), "last": round(px, 2),
                         "ret": px / p.entry_px - 1, "days": p.days,
                         "stop": round(p.entry_px * (1 - ex["stop"]), 2) if ex.get("stop") else None,
                         "trail": round(p.high_water * (1 - ex["trail"]), 2) if ex.get("trail") else None})
    actions = {"sell": [{"ticker": t, "reason": w} for t, w in pend_exit.items()],
               "buy": list(pend_entry)} if last is not None and last in panel_days else {"sell": [], "buy": []}
    return Result(eq, trades, sorted(open_pos, key=lambda x: -x["ret"]), actions)


def stats(res: Result, spy_close: pd.Series, live_start: str | None = None, ew: pd.Series | None = None) -> dict:
    eq = res.equity.dropna()
    if eq.empty:
        return {"n_days": 0}
    spy = spy_close.reindex(eq.index).ffill()
    years = max((eq.index[-1] - eq.index[0]).days / 365.25, 1e-9)
    total = eq.iloc[-1] / eq.iloc[0] - 1
    dd = (eq / eq.cummax() - 1).min()
    tr = pd.DataFrame(res.trades)
    wins = tr[tr.ret > 0] if len(tr) else tr
    losses = tr[tr.ret <= 0] if len(tr) else tr
    gross_w = wins.ret.sum() if len(wins) else 0.0
    gross_l = -losses.ret.sum() if len(losses) else 0.0
    out = {
        "start": eq.index[0].strftime("%Y-%m-%d"), "end": eq.index[-1].strftime("%Y-%m-%d"),
        "n_days": int(len(eq)), "total_return": float(total),
        "spy_return": float(spy.iloc[-1] / spy.iloc[0] - 1) if spy.notna().all() else None,
        "ew_return": (float(ew.reindex(eq.index).ffill().iloc[-1] / ew.reindex(eq.index).ffill().iloc[0] - 1)
                      if ew is not None and ew.reindex(eq.index).notna().any() else None),
        "cagr": float((1 + total) ** (1 / years) - 1) if years >= 0.25 else None,
        "max_drawdown": float(dd),
        "trades": int(len(tr)),
        "win_rate": float(len(wins) / len(tr)) if len(tr) else None,
        "avg_win": float(wins.ret.mean()) if len(wins) else None,
        "avg_loss": float(losses.ret.mean()) if len(losses) else None,
        "profit_factor": float(gross_w / gross_l) if gross_l > 0 else None,
        "avg_days": float(tr.days.mean()) if len(tr) else None,
        "exit_mix": tr.reason.value_counts().to_dict() if len(tr) else {},
    }
    if live_start:
        e = eq[eq.index >= pd.Timestamp(live_start)]
        s = spy.reindex(e.index)
        out["live_return"] = float(e.iloc[-1] / e.iloc[0] - 1) if len(e) > 1 else None
        out["live_spy_return"] = float(s.iloc[-1] / s.iloc[0] - 1) if len(s) > 1 else None
        out["live_trades"] = int((tr.entry_date >= live_start).sum()) if len(tr) else 0
    return {k: (None if isinstance(v, float) and not math.isfinite(v) else v) for k, v in out.items()}


def curve(eq: pd.Series, spy_close: pd.Series, ew: pd.Series | None = None, points: int = 160) -> dict:
    """Downsampled equity vs SPY, both indexed to 100, for charting."""
    eq = eq.dropna()
    if eq.empty:
        return {"dates": [], "strategy": [], "spy": []}
    spy = spy_close.reindex(eq.index).ffill()
    step = max(1, len(eq) // points)
    idx = list(range(0, len(eq), step))
    if idx[-1] != len(eq) - 1:
        idx.append(len(eq) - 1)
    e = eq.iloc[idx] / eq.iloc[0] * 100
    s = spy.iloc[idx] / spy.iloc[0] * 100
    out = {"dates": [d.strftime("%Y-%m-%d") for d in e.index],
           "strategy": [round(float(x), 2) for x in e],
           "spy": [None if pd.isna(x) else round(float(x), 2) for x in s]}
    if ew is not None:
        w = ew.reindex(eq.index).ffill()
        w = w.iloc[idx] / w.iloc[0] * 100
        out["ew"] = [None if pd.isna(x) else round(float(x), 2) for x in w]
    return out
