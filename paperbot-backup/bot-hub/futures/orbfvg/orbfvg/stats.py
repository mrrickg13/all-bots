"""Per-period metrics, all in R after costs unless noted."""
from __future__ import annotations

import math
from collections import OrderedDict

from .sim import Trade


def months_between(first_date: str, last_date: str) -> list[str]:
    y, m = int(first_date[:4]), int(first_date[5:7])
    ly, lm = int(last_date[:4]), int(last_date[5:7])
    out = []
    while (y, m) <= (ly, lm):
        out.append(f"{y:04d}-{m:02d}")
        y, m = (y + 1, 1) if m == 12 else (y, m + 1)
    return out


def summarize(trades: list[Trade], first_date: str, last_date: str) -> dict:
    """first/last_date bound the period so empty months count as 0R."""
    n = len(trades)
    months = months_between(first_date, last_date)
    monthly = OrderedDict((k, 0.0) for k in months)
    for t in trades:
        monthly[t.date[:7]] = monthly.get(t.date[:7], 0.0) + t.net_r
    vals = list(monthly.values())
    tstat = None
    if len(vals) >= 3:
        mu = sum(vals) / len(vals)
        sd = math.sqrt(sum((v - mu) ** 2 for v in vals) / (len(vals) - 1))
        tstat = mu / (sd / math.sqrt(len(vals))) if sd > 0 else None
    if n == 0:
        return {"trades": 0, "months": len(months), "trades_per_month": 0.0,
                "win_rate": None, "avg_gross_r": None, "expectancy_r": None,
                "profit_factor": None, "max_dd_r": 0.0, "longest_losing_streak": 0,
                "total_r": 0.0, "monthly_tstat": tstat, "monthly_r": dict(monthly),
                "avg_cost_r": None, "exit_reasons": {}}
    net = [t.net_r for t in trades]
    wins = [x for x in net if x > 0]
    losses = [x for x in net if x <= 0]
    gl = -sum(losses)
    pf = (sum(wins) / gl) if gl > 0 else float("inf")
    eq = peak = dd = 0.0
    streak = longest = 0
    for x in net:
        eq += x
        peak = max(peak, eq)
        dd = max(dd, peak - eq)
        streak = streak + 1 if x <= 0 else 0
        longest = max(longest, streak)
    reasons = {}
    for t in trades:
        reasons[t.exit_reason] = reasons.get(t.exit_reason, 0) + 1
    return {
        "trades": n,
        "months": len(months),
        "trades_per_month": n / max(1, len(months)),
        "win_rate": len(wins) / n,
        "avg_gross_r": sum(t.gross_r for t in trades) / n,
        "avg_cost_r": sum(t.cost_r for t in trades) / n,
        "expectancy_r": sum(net) / n,
        "profit_factor": pf,
        "max_dd_r": dd,
        "longest_losing_streak": longest,
        "total_r": sum(net),
        "monthly_tstat": tstat,
        "monthly_r": dict(monthly),
        "exit_reasons": reasons,
    }
