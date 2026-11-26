"""Journal-style stats (same metrics as the Reddit post so you can compare)."""
from __future__ import annotations

from collections import defaultdict

from .engine import Trade


def summarize(trades: list[Trade]) -> dict:
    n = len(trades)
    if n == 0:
        return {"trades": 0}
    wins = [t for t in trades if t.pnl_usd > 0]
    losses = [t for t in trades if t.pnl_usd <= 0]
    gw = sum(t.pnl_usd for t in wins)
    gl = -sum(t.pnl_usd for t in losses)
    eq, peak, mdd = 0.0, 0.0, 0.0
    for t in trades:
        eq += t.pnl_usd
        peak = max(peak, eq)
        mdd = max(mdd, peak - eq)
    by_reason = defaultdict(int)
    for t in trades:
        by_reason[t.reason] += 1
    return {
        "trades": n,
        "net_pnl": round(gw - gl, 2),
        "win_rate": round(100 * len(wins) / n, 1),
        "profit_factor": round(gw / gl, 2) if gl else None,
        "avg_winner": round(gw / len(wins), 2) if wins else 0.0,
        "avg_loser": round(-gl / len(losses), 2) if losses else 0.0,
        "avg_r": round(sum(t.r_multiple for t in trades) / n, 3),
        "expectancy_usd": round((gw - gl) / n, 2),
        "avg_hold_sec": round(sum(t.hold_sec for t in trades) / n),
        "largest_winner": max(t.pnl_usd for t in trades),
        "largest_loser": min(t.pnl_usd for t in trades),
        "max_drawdown": round(mdd, 2),
        "long_short": f"{sum(t.side == 'long' for t in trades)}/{sum(t.side == 'short' for t in trades)}",
        "pct_2R_targets": round(100 * sum(t.r_target > 1 for t in trades) / n, 1),
        "exits": dict(by_reason),
        "days_traded": len({t.date for t in trades}),
    }


def print_summary(s: dict) -> None:
    if not s.get("trades"):
        print("No trades.")
        return
    w = max(len(k) for k in s)
    for k, v in s.items():
        print(f"  {k:<{w}}  {v}")
