"""Percentile scoring with pillar/factor weights (same math as stock SwingRank)."""
import numpy as np
import pandas as pd

from .factors import DIRECTION


def score(raw: pd.DataFrame, cfg: dict) -> pd.DataFrame:
    """raw: one row per coin, one column per factor. Returns factor percentiles, pillar scores, total."""
    flip = set(cfg.get("flip") or [])
    out = pd.DataFrame(index=raw.index)
    pct = {}
    for pillar, facs in cfg["factors"].items():
        for f in facs:
            if f not in raw:
                continue
            x = raw[f].astype(float)
            d = DIRECTION.get(f, 1) * (-1 if f in flip else 1)
            pct[f] = (x * d).rank(pct=True) * 100 if x.notna().sum() > 1 else x * np.nan
            out[f"p_{f}"] = pct[f]
    pill_scores = {}
    for pillar, facs in cfg["factors"].items():
        num = pd.Series(0.0, index=raw.index); den = pd.Series(0.0, index=raw.index)
        for f, w in facs.items():
            if f in pct and w:
                has = pct[f].notna()
                num += pct[f].fillna(0) * w * has; den += w * has
        pill_scores[pillar] = (num / den).where(den > 0)
        out[pillar] = pill_scores[pillar]
    num = pd.Series(0.0, index=raw.index); den = pd.Series(0.0, index=raw.index)
    for pillar, w in cfg["pillars"].items():
        if pillar in pill_scores and w:
            has = pill_scores[pillar].notna()
            num += pill_scores[pillar].fillna(0) * w * has; den += w * has
    out["score"] = (num / den).where(den > 0)
    out["rank"] = out["score"].rank(ascending=False, method="min")
    return out.sort_values("score", ascending=False)
