"""Where a stock sits in the day's ranking, in a form other tools can store and compare.

Used two ways, with the SAME definitions so results line up:
  * `form4-study` (backtest): historical Form 4 events joined to that day's scores
  * `/api/score/{ticker}` (live): stock-copy tags each new paper trade

pct     = percentile of the total score among every scored stock that day (0 = worst, 1 = best)
bucket  = top (pct >= 2/3) | mid | bottom | unranked (not in SwingRank's universe / no score)
ex_sm   = the same total with the smart_money pillar left out. Insider buying is part of
          smart_money, so a Form 4 buy lifts its own score; ex_sm asks whether the REST of
          the ranking adds anything on top of the insider signal.
"""
from __future__ import annotations

import numpy as np
import pandas as pd

TOP, MID, BOTTOM, UNRANKED = "top", "mid", "bottom", "unranked"
ORDER = [TOP, MID, BOTTOM, UNRANKED]
EXCLUDE_PILLAR = "smart_money"


def pillar_weights(cfg: dict) -> dict[str, float]:
    fs = cfg.get("factors") or {}
    return {p: float(w) for p, w in (cfg.get("pillars") or {}).items()
            if w and float(w) > 0 and any(float(x or 0) > 0 for x in (fs.get(p) or {}).values())}


def total_without(table: pd.DataFrame, cfg: dict, drop: str = EXCLUDE_PILLAR) -> pd.Series:
    """Weighted average of the pillars that have data, leaving one pillar out
    (same missing-data rule as scoring.score)."""
    pw = {p: w for p, w in pillar_weights(cfg).items() if p != drop and f"pillar_{p}" in table.columns}
    if not pw:
        return pd.Series(np.nan, index=table.index)
    P = table[[f"pillar_{p}" for p in pw]].astype(float)
    W = pd.Series(list(pw.values()), index=P.columns)
    wsum = P.notna().mul(W, axis=1).sum(axis=1)
    return P.fillna(0).mul(W, axis=1).sum(axis=1) / wsum.replace(0, np.nan)


def pct_rank(s: pd.Series) -> pd.Series:
    """0..1 percentile among non-missing values (midpoint method, like scoring._pct)."""
    s = pd.to_numeric(s, errors="coerce")
    return (s.rank(method="average") - 0.5) / max(int(s.count()), 1)


def bucket(p) -> str:
    if p is None or (isinstance(p, float) and np.isnan(p)) or pd.isna(p):
        return UNRANKED
    return TOP if p >= 2 / 3 else MID if p >= 1 / 3 else BOTTOM


def annotate(table: pd.DataFrame, cfg: dict) -> pd.DataFrame:
    """Adds pct, bucket, total_ex_sm, pct_ex_sm, bucket_ex_sm to a scored table (one day)."""
    out = table.copy()
    out["pct"] = pct_rank(out["total"])
    out["bucket"] = out["pct"].map(bucket)
    out["total_ex_sm"] = total_without(out, cfg)
    out["pct_ex_sm"] = pct_rank(out["total_ex_sm"])
    out["bucket_ex_sm"] = out["pct_ex_sm"].map(bucket)
    return out


def norm_ticker(t: str) -> list[str]:
    """SEC/eToro spellings -> candidates as Yahoo/SwingRank spell them (BRK.B -> BRK-B)."""
    t = (t or "").strip().upper()
    cands = [t]
    for a, b in ((".", "-"), ("/", "-")):
        if a in t:
            cands.append(t.replace(a, b))
    return cands
