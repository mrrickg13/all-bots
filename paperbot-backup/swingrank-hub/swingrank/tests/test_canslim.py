"""O'Neil / CAN SLIM additions: price geometry, market direction, sell rules, checklist."""
import numpy as np
import pandas as pd
import pytest

from swingrank import canslim, market, paper
from swingrank.factors import compute_price_factors


def _base_then_breakout():
    up = np.linspace(100, 150, 140)          # +50% prior uptrend
    dip = np.linspace(150, 128, 20)          # ~15% correction
    rec = np.linspace(128, 149, 79)          # right side of the base
    a = np.concatenate([up, dip, rec, [149.5, 156]])
    return np.concatenate([np.full(260 - len(a), 100.0), a])


def test_base_geometry_and_rs():
    idx = pd.bdate_range("2025-01-01", periods=260)
    close = pd.DataFrame({"A": _base_then_breakout(), "B": np.linspace(200, 100, 260)}, index=idx)
    vol = pd.DataFrame(1e6, index=idx, columns=close.columns)
    vol.iloc[-1] = 2e6
    f = compute_price_factors(close, vol, pd.Series(np.linspace(100, 110, 260), index=idx))
    a = f.loc["A"]
    assert a.pivot_dist == pytest.approx(156 / 150 - 1, abs=1e-3)
    assert a.base_weeks == pytest.approx(20, abs=0.5)
    assert a.base_depth == pytest.approx(1 - 128 / 150, abs=1e-3)
    assert a.prior_uptrend > 0.30
    assert a.rs_rating > f.loc["B", "rs_rating"]
    assert canslim.breakout_today(a.to_dict())
    assert not canslim.breakout_today(f.loc["B"].to_dict())


def test_market_state_follow_through_and_distribution():
    path = np.r_[np.linspace(100, 120, 100), np.linspace(120, 105, 30), [105.5, 106, 106.3, 108],
                 np.linspace(108, 125, 136)]
    idx = pd.bdate_range("2024-01-01", periods=len(path))
    vol = np.full(len(path), 1e8)
    vol[133] = 1.5e8                                                   # day 4 of the rally, +1.9%, more volume
    ms = market.market_state(pd.Series(path, idx), pd.Series(vol, idx))
    assert ms.state.iloc[99] == market.UPTREND
    assert ms.state.iloc[129] == market.CORRECTION                   # −8% from the peak
    assert ms.ftd.iloc[133] and ms.state.iloc[133] == market.UPTREND
    assert ms.ftd.sum() == 1
    # distribution days: down closes on rising volume
    c = pd.Series(np.r_[np.full(10, 100.0), [99.5, 99.0, 98.5, 98.0, 97.5, 97.0, 96.6]], pd.bdate_range("2024-01-01", periods=17))
    v = pd.Series(np.r_[np.full(10, 1e8), np.arange(1, 8) * 1e8 + 1e8], c.index)
    ms = market.market_state(c, v)
    assert ms.dist_days.iloc[-1] == 7 and ms.state.iloc[-1] == market.CORRECTION
    assert ms.state.iloc[-3] == market.PRESSURE


def _bars(path_by_ticker, start="2025-01-01"):
    n = len(next(iter(path_by_ticker.values())))
    idx = pd.bdate_range(start, periods=n)
    C = pd.DataFrame(path_by_ticker, index=idx)
    return {"Open": C.copy(), "High": C * 1.001, "Low": C * 0.999, "Close": C,
            "Volume": pd.DataFrame(1e6, index=idx, columns=C.columns)}


def _strategy(exit_rules, **kw):
    return {"label": "t", "entry": {"max_rank": 1}, "exit": exit_rules, "max_positions": 1,
            "slippage": 0.0, "start_capital": 1000, "regime": None, "regime_exit": False, **kw}


def _panel(bars, rows=None):
    days = bars["Close"].index
    out = {}
    for i, d in enumerate(days):
        extra = (rows or {}).get(i, {})
        out[d.strftime("%Y-%m-%d")] = pd.DataFrame(
            {"rank": [1], "total": [90], "signals": [0], "badges": [""], **{k: [v] for k, v in extra.items()}},
            index=["A"])
    return out


def test_fast_hold_eight_week_rule():
    # +25% within a week, then drifts up: plain target sells at +20%, fast_hold keeps it 40 days
    path = np.r_[[100.0], np.linspace(100, 125, 6), np.linspace(125, 140, 60)]
    bars = _bars({"A": path, "SPY": np.full(len(path), 100.0)})
    panel = _panel(bars)
    plain = paper.simulate(_strategy({"stop": 0.08, "target": 0.20}), panel, bars)
    held = paper.simulate(_strategy({"stop": 0.08, "target": 0.20, "fast_hold": {"within": 15, "hold": 40}}),
                          panel, bars)
    assert plain.trades[0]["reason"] == "target"
    assert held.trades[0]["reason"] == "8wk"
    assert held.trades[0]["ret"] > plain.trades[0]["ret"]


def test_lock_stops_a_gainer_turning_into_a_loss():
    path = np.r_[[100.0], np.linspace(100, 118, 10), np.linspace(118, 85, 20)]
    bars = _bars({"A": path, "SPY": np.full(len(path), 100.0)})
    res = paper.simulate(_strategy({"stop": 0.08, "lock": {"after": 0.15, "at": -0.03}}), _panel(bars), bars)
    t = res.trades[0]
    assert t["reason"] == "lock"
    assert -0.06 < t["ret"] < -0.02          # ~−3%, a little worse when it gaps through the level


def test_min_rs_exit_and_ftd_regime_blocks_buys():
    path = np.linspace(100, 110, 30)
    bars = _bars({"A": path, "SPY": np.linspace(120, 100, 30)})        # SPY falling 17% -> correction
    rows = {i: {"rs_rating": 85 if i < 10 else 60} for i in range(30)}
    res = paper.simulate(_strategy({"min_rs": 70}), _panel(bars, rows), bars)
    assert res.trades and res.trades[0]["reason"] == "rs"
    # O'Neil M: no new buys after the market falls into correction
    spy = np.r_[np.linspace(120, 100, 30)]
    bars = _bars({"A": path, "SPY": spy})
    blocked = paper.simulate(_strategy({"max_days": 1}, regime="ftd"), _panel(bars, rows), bars)
    ms = market.market_state(bars["Close"]["SPY"], bars["Volume"]["SPY"])
    first_corr = ms.index[ms.state.eq(market.CORRECTION)][0]
    assert blocked.trades
    assert all(pd.Timestamp(t["entry_date"]) <= first_corr + pd.offsets.BDay(1) for t in blocked.trades)


def test_checklist_reads_the_book_thresholds():
    row = {"eps_q_yoy": 0.40, "eps_q_yoy_prev": 0.30, "eps_ttm_yoy": 0.30, "roe": 0.20, "pivot_dist": 0.02,
           "base_weeks": 8, "base_depth": 0.2, "ud_vol_ratio": 1.3, "rs_rating": 92, "inst_ownership": 0.6}
    cl = {c["letter"]: c["ok"] for c in canslim.checklist(row, {"state": market.UPTREND})}
    assert all(cl.values())
    cl = {c["letter"]: c["ok"] for c in canslim.checklist({"eps_q_yoy": 0.08, "rs_rating": 40}, None)}
    assert cl["C"] is False and cl["L"] is False and cl["M"] is None and cl["A"] is None
    assert canslim.summary({"rs_rating": 95}, {"state": market.CORRECTION}) == (1, 2)
