"""Signal stacking: do combinations of signals predict big moves better than single ones?

A signal stays "active" for WINDOW trading days after it fires, so an earnings beat on Monday and
a volume breakout on Wednesday count as firing together. A combination's event is the first day
all of its parts are active at once.

Every single signal, pair and triple is scored on:
  * P(+15% within 20 days) and its lift over a random stock-day,
  * average 20-day return vs the average stock, with a t-stat that counts each week once.
Combinations are RANKED on the first 60% of the history and CHECKED on the last 40%. With
hundreds of combinations tested, several will look great in-sample by luck; only the ones that
still beat the base rate on the held-out stretch are worth paper-trading.
"""
from __future__ import annotations

import itertools
import json
import logging
from datetime import datetime, timezone

import numpy as np
import pandas as pd

from . import research, storage
from .config import db_path, load_profile
from .survivorship import features
from .trace import SIGNALS, event_signals, forward_big, price_signals

log = logging.getLogger(__name__)

WINDOW = 5
SPLIT = 0.6
HISTORY_DAYS = 504          # ~2 years: what the earnings / analyst / insider history covers
EXTRA_STATES = {
    "uptrend": "In an uptrend (above 50- and 200-day)",
    "rs_strong": "RS rating ≥ 80",
    "rs_weak": "RS rating < 30",
}


def out_file():
    return db_path().parent / "combos.json"


def _event_matrix(ev: pd.DataFrame, kind: str, idx: pd.DatetimeIndex, cols: pd.Index) -> pd.DataFrame:
    e = ev[(ev.kind == kind) & ev.ticker.isin(cols)]
    m = pd.DataFrame(False, index=idx, columns=cols)
    if e.empty:
        return m
    pos = idx.searchsorted(e.date.to_numpy())                 # weekend / holiday -> next trading day
    ok = pos < len(idx)
    for p, t in zip(pos[ok], e.ticker.to_numpy()[ok]):
        m.iat[p, m.columns.get_loc(t)] = True
    return m


def signal_matrices(con, bars, start, end) -> dict[str, pd.DataFrame]:
    """name -> days x tickers bool, True on the day the signal fires (states: True while true)."""
    C = bars["Close"]
    idx, cols = C.index, C.columns
    ev = event_signals(con, start.strftime("%Y-%m-%d"), end.strftime("%Y-%m-%d"))
    out = {k: v.reindex(index=idx, columns=cols).fillna(False).astype(bool) for k, v in price_signals(bars).items()}
    for k in SIGNALS:
        if k not in out:
            out[k] = _event_matrix(ev, k, idx, cols)
    f = features(bars)
    ma200 = C.rolling(200, min_periods=200).mean()
    out["uptrend"] = ((f["ext50"] > 0) & (C > ma200)).fillna(False)
    out["rs_strong"] = (f["rs"] >= 80).fillna(False)
    out["rs_weak"] = (f["rs"] < 30).fillna(False)
    return out


def _active(m: pd.DataFrame, state: bool) -> np.ndarray:
    a = m.to_numpy(dtype=bool)
    if state:
        return a
    out = a.copy()
    for k in range(1, WINDOW):                                 # fired within the last WINDOW days
        out[k:] |= a[:-k]
    return out


def _stats(M: np.ndarray, B: np.ndarray, X: np.ndarray, weeks: np.ndarray, rows: slice, base: float) -> dict:
    m = M[rows]
    n = int(m.sum())
    if n == 0:
        return {"n": 0}
    b, x = B[rows][m], X[rows][m]
    p = float(np.nanmean(b))
    out = {"n": n, "p_big": p, "lift": p / base if base else None, "excess": float(np.nanmean(x))}
    per_day_n = m.sum(axis=1)
    per_day_x = np.where(m, np.nan_to_num(X[rows]), 0).sum(axis=1)
    wk = pd.DataFrame({"w": weeks[rows], "n": per_day_n, "x": per_day_x}).groupby("w").sum()
    wk = wk[wk.n > 0]
    v = (wk.x / wk.n).to_numpy()
    out["weeks"] = int(len(v))
    out["t_weekly"] = float(v.mean() / (v.std(ddof=1) / np.sqrt(len(v)))) if len(v) >= 5 and v.std(ddof=1) > 0 else None
    return out


def run(weights: str | None = None, universe: str | None = None, max_size: int = 3,
        min_n: int = 40, top: int = 20) -> dict:
    cfg = load_profile(weights)
    con = storage.connect(db_path())
    try:
        end_all = pd.read_sql("SELECT MAX(date) AS d FROM bars", con)["d"].iloc[0]
        start_load = (pd.Timestamp(end_all) - pd.Timedelta(days=int((HISTORY_DAYS + 300) * 1.5))).strftime("%Y-%m-%d")
        bars = storage.load_bars(con, start_load)
        C = bars["Close"]
        idx = C.index
        rows_all = idx[max(0, len(idx) - HISTORY_DAYS - 20): len(idx) - 20]     # need 20 days forward
        sig = signal_matrices(con, bars, rows_all[0] - pd.Timedelta(days=10), idx[-1])
    finally:
        con.close()

    mode = research.universe_mode(cfg, universe)
    mask = None
    if mode != "all":
        try:
            mask = research.membership_mask(mode, idx, C.columns)
        except Exception as e:
            log.warning("combos: %s universe unavailable (%s) — using all tickers", mode, e)
            mode = "all"
    ew = research.benchmark(bars, mask)
    O = bars["Open"]
    BO = ew[0].reindex(idx).to_numpy()
    BC = ew[1].reindex(idx).to_numpy()
    entry = O.shift(-1).to_numpy(dtype=float)
    exit_ = C.shift(-20).to_numpy(dtype=float)
    bench = (np.roll(BC, -20) / np.roll(BO, -1) - 1)[:, None]
    X = exit_ / entry - 1 - bench
    B = forward_big(bars).to_numpy(dtype=float)

    r0, r1 = idx.get_loc(rows_all[0]), idx.get_loc(rows_all[-1]) + 1
    keep_cols = np.array([c != "SPY" for c in C.columns])
    valid = C.notna().to_numpy() & np.isfinite(X) & keep_cols[None, :]
    if mask is not None:
        valid &= mask.reindex(index=idx, columns=C.columns).fillna(False).to_numpy(dtype=bool)
    valid[:r0] = False
    valid[r1:] = False
    split = r0 + int((r1 - r0) * SPLIT)
    train, test = slice(r0, split), slice(split, r1)
    weeks = np.array(idx.to_period("W").astype(str))
    base_tr = float(np.nanmean(B[train][valid[train]]))
    base_te = float(np.nanmean(B[test][valid[test]]))

    labels = {**SIGNALS, **EXTRA_STATES}
    active = {k: _active(m, k in EXTRA_STATES) for k, m in sig.items()}
    names = [k for k in labels if k in active and active[k][r0:r1].any()]
    triggers = [k for k in names if k not in EXTRA_STATES]       # a combo needs at least one real event

    NESTED = [{"earn_beat", "earn_big_beat"}, {"new_high", "breakout"}, {"rs_strong", "rs80"},
              {"rs_strong", "rs_weak"}, {"earn_beat", "earn_miss"}, {"earn_big_beat", "earn_miss"},
              {"analyst_up", "analyst_down"}]
    seen: dict[tuple, tuple] = {}
    results = []
    for size in range(1, max_size + 1):
        for combo in itertools.combinations(names, size):
            if not any(c in triggers for c in combo):
                continue
            if any(n_ <= set(combo) for n_ in NESTED):
                continue
            A = np.logical_and.reduce([active[c] for c in combo])
            first = A & ~np.vstack([np.zeros((1, A.shape[1]), bool), A[:-1]])    # first day all are active
            M = first & valid
            if M[train].sum() < min_n:
                continue
            key = (int(M[train].sum()), int(M[test].sum()))
            if size > 1 and any(seen.get(sub) == key for sub in itertools.combinations(combo, size - 1)):
                continue                                   # adding this signal changed nothing
            seen[combo] = key
            tr = _stats(M, B, X, weeks, train, base_tr)
            te = _stats(M, B, X, weeks, test, base_te)
            results.append({"combo": list(combo), "label": " + ".join(labels[c] for c in combo),
                            "size": size, "train": tr, "test": te})
    log.info("combos: %d combinations with ≥ %d in-sample events", len(results), min_n)

    def tr_key(r):
        return (r["train"].get("lift") or 0) * min(1.0, r["train"]["n"] / 100)    # shrink tiny samples

    ranked = sorted(results, key=tr_key, reverse=True)
    def holds(r):
        te = r["test"]
        return te.get("n", 0) >= 20 and (te.get("lift") or 0) >= 1.3 and (te.get("excess") or -1) > 0
    out = research._clean({
        "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "universe": mode, "window_days": WINDOW,
        "train": [idx[r0].strftime("%Y-%m-%d"), idx[split - 1].strftime("%Y-%m-%d")],
        "test": [idx[split].strftime("%Y-%m-%d"), idx[r1 - 1].strftime("%Y-%m-%d")],
        "base": {"train": base_tr, "test": base_te}, "n_tested": len(results),
        "singles": [r for r in results if r["size"] == 1],
        "top": ranked[:top],
        "holds_up": [r for r in ranked if holds(r)][:top],
    })
    out_file().write_text(json.dumps(out))
    return out


def print_report(out: dict) -> None:
    pc = lambda x: "—" if x is None else f"{x:+.2%}"
    lf = lambda x: "—" if x is None else f"{x:.1f}×"
    tt = lambda x: "—" if x is None else f"{x:+.1f}"
    print(f"signal stacking · universe {out['universe']} · signals count together if they fire within "
          f"{out['window_days']} trading days")
    print(f"  picked on {out['train'][0]} → {out['train'][1]} · checked on {out['test'][0]} → {out['test'][1]} (unseen)")
    print(f"  base rate of +15% within 20 days: {out['base']['train']:.1%} in-sample, {out['base']['test']:.1%} held-out"
          f" · {out['n_tested']} combinations tested")

    def table(rows, title):
        print(f"\n{title}")
        print(f"  {'':<2}{'signals':<70}{'n':>6}{'lift':>6}{'vs avg':>8}{'t/wk':>6}   {'n':>5}{'lift':>6}{'vs avg':>8}{'t/wk':>6}")
        print(f"  {'':<72}{'— picked on (in-sample) —':>26}   {'— checked on (held-out) —':>25}")
        for r in rows:
            a, b = r["train"], r["test"]
            ok = "✓" if b.get("n", 0) >= 20 and (b.get("lift") or 0) >= 1.3 and (b.get("excess") or -1) > 0 else " "
            print(f"  {ok} {r['label'][:69]:<69}{a['n']:>6}{lf(a.get('lift')):>6}{pc(a.get('excess')):>8}"
                  f"{tt(a.get('t_weekly')):>6}   {b.get('n', 0):>5}{lf(b.get('lift')):>6}{pc(b.get('excess')):>8}"
                  f"{tt(b.get('t_weekly')):>6}")

    table(sorted(out["singles"], key=lambda r: -(r["train"].get("lift") or 0)), "SINGLE SIGNALS (reference)")
    table(out["top"], "BEST COMBINATIONS IN-SAMPLE; ✓ = still ≥ 1.3× lift and beat the average stock on held-out data")
    if out["holds_up"]:
        print("\nheld up out-of-sample (paper-trade these before trusting them):")
        for r in out["holds_up"][:10]:
            print(f"  ✓ {r['label']}   held-out: n {r['test']['n']}, lift {lf(r['test'].get('lift'))}, "
                  f"{pc(r['test'].get('excess'))} vs avg stock")
    else:
        print("\nnothing held up out-of-sample.")
    print("\n  lift = chance of +15% within 20 days ÷ the base rate. 'vs avg' = 20-day return minus the average "
          "stock.\n  t/wk counts each week once, so a single crash week can't fake significance.")
