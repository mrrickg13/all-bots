"""Confluence: independent yes/no signals per ticker, so you can filter for stocks where
several unrelated sources agree. Thresholds live under `confluence:` in the weights file.

Unlike the score (a weighted blend), each signal is a plain threshold, which makes
"momentum + insider buying + an elite trader posted it" easy to see at a glance.
"""
from __future__ import annotations

import pandas as pd

DEFAULTS = {
    "momentum_pillar_min": 70,      # momentum pillar percentile
    "revisions_pillar_min": 70,     # revisions pillar percentile
    "insider_buyers_min": 1,        # distinct insiders buying, last 30 days
    "elite_mentions_min": 1,        # tracked X traders who posted the $cashtag, last 7 days
    "congress_net_buyers_min": 1,   # members of Congress net buying, disclosed last 30 days
}

# key, badge letter, label, kind ("pillar" uses the scored table, "raw" uses raw factor values)
SIGNALS = [
    ("momentum", "M", "Momentum leader", "pillar", "pillar_momentum", "momentum_pillar_min"),
    ("revisions", "R", "Estimates rising", "pillar", "pillar_revisions", "revisions_pillar_min"),
    ("insider", "I", "Insider buying", "raw", "insider_cluster_30d", "insider_buyers_min"),
    ("elite", "X", "Elite trader posted it", "raw", "elite_mentions_7d", "elite_mentions_min"),
    ("congress", "C", "Congress net buying", "raw", "congress_net_buyers_30d", "congress_net_buyers_min"),
]


def thresholds(cfg: dict) -> dict:
    return {**DEFAULTS, **(cfg.get("confluence") or {})}


def compute(table: pd.DataFrame, raw: pd.DataFrame, cfg: dict) -> pd.DataFrame:
    """Returns ticker-indexed frame: sig_<key> bools, signals (count), badges (e.g. 'MIX')."""
    th = thresholds(cfg)
    out = pd.DataFrame(index=table.index)
    for key, _, _, kind, col, tkey in SIGNALS:
        src = table if kind == "pillar" else raw
        vals = pd.to_numeric(src[col], errors="coerce").reindex(table.index) if col in src else \
            pd.Series(float("nan"), index=table.index)
        out[f"sig_{key}"] = (vals >= th[tkey]).fillna(False)
    sig_cols = [f"sig_{k}" for k, *_ in SIGNALS]
    out["signals"] = out[sig_cols].sum(axis=1).astype(int)
    out["badges"] = out[sig_cols].apply(
        lambda r: "".join(b for (k, b, *_), v in zip(SIGNALS, r) if v), axis=1)
    return out
