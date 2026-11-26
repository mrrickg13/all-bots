"""Normalization, weighting, and explainable contributions.

Score identity (holds per ticker):
    total = 50 + sum(contribution)       contribution = eff_weight * (factor_score - 50)
    (with shrink_by_coverage on: total = 50 + coverage * sum(contribution))
"""
from __future__ import annotations

import numpy as np
import pandas as pd

from .factors import lower_is_better


def _pct(s: pd.Series) -> pd.Series:
    """Midpoint percentile in (0,1): a lone value or the median scores 0.5."""
    return (s.rank(method="average") - 0.5) / s.count()


def normalize(raw: pd.DataFrame, sectors: pd.Series, cfg: dict) -> pd.DataFrame:
    """All factors at once: one rank pass for the universe, one grouped pass for sectors."""
    mode = cfg.get("normalize", "sector_percentile")
    min_group = int(cfg.get("min_sector_size", 8))
    lower = lower_is_better() ^ set(cfg.get("flip") or [])
    X = raw.apply(pd.to_numeric, errors="coerce").astype(float)
    flip_cols = [c for c in X.columns if c in lower]
    if flip_cols:
        X[flip_cols] = -X[flip_cols]
    uni = (X.rank(method="average") - 0.5) / X.count()
    if mode != "sector_percentile":
        return uni * 100
    sectors = sectors.reindex(X.index)
    if not sectors.notna().any():
        return uni * 100
    g = X.groupby(sectors.values, dropna=True)
    cnt = g.transform("count")
    sec = (g.rank(method="average") - 0.5) / cnt
    sec = sec.reindex(X.index)
    cnt = cnt.reindex(X.index)
    return sec.where(cnt >= min_group, uni) * 100


def score(raw: pd.DataFrame, meta: pd.DataFrame, cfg: dict, explain: bool = True):
    """raw: ticker x factor raw values. meta: ticker-indexed (sector, name, price, adv20).

    Returns (table, contributions):
      table          one row per ticker: total, coverage, pillar_<p> scores, eligible
      contributions  long frame: ticker, pillar, factor, raw, score, eff_weight, contribution
    """
    pillars = {p: float(w) for p, w in cfg["pillars"].items() if w > 0}
    factors = {p: {f: float(w) for f, w in (cfg["factors"].get(p) or {}).items() if w > 0}
               for p in pillars}
    factors = {p: fs for p, fs in factors.items() if fs}
    pillars = {p: w for p, w in pillars.items() if p in factors}

    needed = sorted({f for fs in factors.values() for f in fs})
    raw = raw.reindex(columns=needed)
    sectors = meta.get("sector", pd.Series(dtype=object))
    scores = normalize(raw, sectors, cfg)
    # per-pillar override, e.g. normalize_by_pillar: {momentum: universe_percentile}
    # (ranking momentum within each sector throws away whole-sector moves)
    for p, mode in (cfg.get("normalize_by_pillar") or {}).items():
        cols = [f for f in (factors.get(p) or {}) if f in scores.columns]
        if cols and mode != cfg.get("normalize", "sector_percentile"):
            scores[cols] = normalize(raw[cols], sectors, {**cfg, "normalize": mode})[cols]

    pw_total = sum(pillars.values())
    pillar_scores, within_eff, nominal = {}, {}, {}
    for p, fs in factors.items():
        W = pd.Series(fs)
        S = scores[W.index]
        present = S.notna().astype(float)
        wsum = present.mul(W, axis=1).sum(axis=1)
        pillar_scores[p] = S.fillna(0).mul(W, axis=1).sum(axis=1) / wsum.replace(0, np.nan)
        within_eff[p] = present.mul(W, axis=1).div(wsum.replace(0, np.nan), axis=0)
        for f, w in fs.items():
            nominal[(p, f)] = (pillars[p] / pw_total) * (w / W.sum())

    P = pd.DataFrame(pillar_scores)
    PW = pd.Series(pillars)
    p_present = P.notna().astype(float)
    p_wsum = p_present.mul(PW, axis=1).sum(axis=1)
    total = P.fillna(0).mul(PW, axis=1).sum(axis=1) / p_wsum.replace(0, np.nan)
    p_eff = p_present.mul(PW, axis=1).div(p_wsum.replace(0, np.nan), axis=0)

    rows = []
    coverage = pd.Series(0.0, index=raw.index)
    exempt = set(cfg.get("coverage_exempt") or [])      # event-only pillars (e.g. pre_earnings)
    cov_total = sum(nom for (p, f), nom in nominal.items() if p not in exempt) or 1.0
    for (p, f), nom in nominal.items():
        has = scores[f].notna()
        if p not in exempt:
            coverage += has.astype(float) * nom / cov_total
        if not explain:
            continue
        eff = (p_eff[p] * within_eff[p][f]).fillna(0)
        rows.append(pd.DataFrame({
            "ticker": raw.index, "pillar": p, "factor": f,
            "raw": raw[f].values, "score": scores[f].values,
            "eff_weight": eff.values,
            "contribution": (eff * (scores[f] - 50)).fillna(0).values,
        }))
    contrib = pd.concat(rows, ignore_index=True) if rows else pd.DataFrame()
    if cfg.get("shrink_by_coverage") and len(contrib):
        contrib["eff_weight"] *= contrib["ticker"].map(coverage.clip(0, 1)).values
        contrib["contribution"] *= contrib["ticker"].map(coverage.clip(0, 1)).values

    if cfg.get("shrink_by_coverage"):
        # thin data -> pull toward 50, so a stock scored on 70% of the weight can't out-rank a
        # fully covered one on the strength of its few factors alone
        total = 50 + coverage.reindex(total.index).clip(0, 1) * (total - 50)
    table = pd.DataFrame({"total": total, "coverage": coverage})
    for p in pillars:
        table[f"pillar_{p}"] = P[p]
    table = table.join(meta, how="left")
    table["eligible"] = eligible(table, cfg)
    table = table.sort_values("total", ascending=False, na_position="last")
    table["rank"] = np.nan
    elig = table["eligible"] & table["total"].notna()
    table.loc[elig, "rank"] = np.arange(1, elig.sum() + 1)
    table.index.name = "ticker"
    return table, contrib


def eligible(table: pd.DataFrame, cfg: dict) -> pd.Series:
    u = cfg.get("universe") or {}
    ok = pd.Series(True, index=table.index)
    if "price" in table and u.get("min_price") is not None:
        ok &= table["price"].fillna(0) >= u["min_price"]
    if "adv20" in table and u.get("min_avg_dollar_vol") is not None:
        ok &= table["adv20"].fillna(0) >= u["min_avg_dollar_vol"]
    ok &= table["coverage"] >= float(u.get("min_coverage", 0))
    return ok
