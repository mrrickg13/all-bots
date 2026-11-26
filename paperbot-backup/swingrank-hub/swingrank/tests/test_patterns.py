"""Each detector must fire on the breakout day, not before, and only once."""
import numpy as np
import pandas as pd

from swingrank import patterns as P


def _bars(close, vol=None, spread=0.004, gap_open=None):
    idx = pd.bdate_range("2024-01-01", periods=len(close))
    c = pd.Series(close, index=idx, dtype=float)
    o = c.shift(1).fillna(c.iloc[0])
    if gap_open is not None:
        for k, v in gap_open.items():
            o.iloc[k] = v
    h = np.maximum(o, c) * (1 + spread)
    lo = np.minimum(o, c) * (1 - spread)
    v = pd.Series(1e6 if vol is None else vol, index=idx, dtype=float)
    f = lambda s: pd.DataFrame({"X": s, "SPY": c * 0 + 400})
    return {"Open": f(o), "High": f(h), "Low": f(lo), "Close": f(c), "Volume": f(v)}


def _fires(name, bars):
    e = P.detect(bars, [name])[name]["X"]
    return list(np.flatnonzero(e.values))


def _uptrend_base(n=260, start=50.0, end=100.0):
    return list(np.linspace(start, end, n))


def test_bull_flag():
    base = [50.0] * 230
    pole = list(np.linspace(50, 62, 20))                 # +24%
    flag = [61.5, 61.0, 60.6, 61.2, 60.8, 60.4, 60.9, 60.5, 60.2, 60.6]
    close = base + pole + flag + [63.5] + [64.0] * 25
    k = len(base) + len(pole) + len(flag)
    assert _fires("Bull flag", _bars(close)) == [k]


def test_tight_base_breakout_needs_uptrend_and_calm():
    up = _uptrend_base(240, 40, 100)
    rng = np.random.default_rng(0)
    wild = list(100 + rng.normal(0, 3, 30))               # high ATR so the base below reads as contraction
    calm = list(100 + np.sin(np.arange(20)) * 0.8)
    close = up + wild + calm + [104.0] + [104.5] * 25
    k = len(up) + len(wild) + len(calm)
    assert k in _fires("Tight base breakout", _bars(close))
    assert all(i >= k for i in _fires("Tight base breakout", _bars(close)))


def test_cup_and_handle():
    pre = list(np.linspace(60, 100, 220))
    cup = list(100 - 22 * np.sin(np.linspace(0, np.pi, 45)))     # down 22% and back
    handle = [99.0, 98.0, 97.5, 98.2, 97.8, 98.5, 98.0, 98.6]
    close = pre + cup + handle + [102.0] + [102.5] * 25
    k = len(pre) + len(cup) + len(handle)
    assert _fires("Cup and handle", _bars(close)) == [k]


def test_double_bottom():
    pre = list(np.linspace(80, 100, 200))
    leg = list(np.linspace(100, 70, 20)) + list(np.linspace(70, 82, 15)) + list(np.linspace(82, 70.5, 15)) \
        + list(np.linspace(70.5, 81, 14))
    close = pre + leg + [84.0] + [84.5] * 25
    k = len(pre) + len(leg)
    f = _fires("Double bottom", _bars(close))
    assert k in f and all(i >= k for i in f)


def test_52w_breakout_first_day_only():
    close = list(np.linspace(50, 100, 150)) + list(np.linspace(100, 90, 60)) + list(np.linspace(90, 99, 60)) \
        + [101.0, 102.0, 103.0] + [103.0] * 25
    k = 150 + 60 + 60
    assert _fires("52-week high breakout", _bars(close)) == [k]


def test_volume_variant_requires_volume():
    close = list(np.linspace(50, 100, 150)) + list(np.linspace(100, 90, 60)) + list(np.linspace(90, 99, 60)) \
        + [101.0] + [101.0] * 25
    k = 270
    vol = np.full(len(close), 1e6)
    assert _fires("52-week high breakout + volume", _bars(close, vol)) == []
    vol[k] = 2e6
    assert _fires("52-week high breakout + volume", _bars(close, vol)) == [k]


def test_pullback_to_50ma():
    up = _uptrend_base(250, 40, 100)
    run = list(np.linspace(100, 115, 10))
    back = list(np.linspace(114, 100, 12))
    close = up + run + back + [101.5] * 25
    f = _fires("Pullback to 50-day in uptrend", _bars(close))
    assert len(f) >= 1 and f[0] >= len(up) + len(run)


def test_gap_up():
    close = [50.0] * 80 + [54.0] + [54.0] * 25
    vol = np.full(len(close), 1e6); vol[80] = 3e6
    b = _bars(close, vol, gap_open={80: 52.5})
    assert _fires("Gap up on volume", b) == [80]


def test_no_lookahead():
    """Changing prices AFTER day k must not change signals up to day k."""
    rng = np.random.default_rng(3)
    close = list(np.cumprod(1 + rng.normal(0.001, 0.02, 400)) * 50)
    a = P.detect(_bars(close))
    close2 = close[:300] + list(np.array(close[300:]) * 1.5)
    b = P.detect(_bars(close2))
    for n in a:
        assert a[n]["X"].iloc[:300].equals(b[n]["X"].iloc[:300]), n


def test_trade_returns():
    o = {"ret": pd.DataFrame({"A": [0.03, 0.05, np.nan]}), "up_now": pd.DataFrame({"A": [1.0, 0.0, 0.0]}),
         "dn_now": pd.DataFrame({"A": [0.0, 1.0, 0.0]}), "matured": pd.DataFrame({"A": [True, True, False]})}
    r = P.trade_returns(o, {"gain": 0.10, "stop": 0.07, "days": 20})["A"].tolist()
    assert r[0] == 0.10 and r[1] == -0.07 and np.isnan(r[2])
