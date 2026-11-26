"""Survivorship check: removed losers must show up point-in-time and be missing from survivors."""
import numpy as np
import pandas as pd
import pytest

from swingrank import storage, survivorship
from swingrank.providers import membership, universe


def _ohlcv(C):
    return {"Open": C.copy(), "High": C * 1.01, "Low": C * 0.99, "Close": C,
            "Volume": pd.DataFrame(1e6, index=C.index, columns=C.columns)}


@pytest.fixture()
def world(tmp_path, monkeypatch):
    monkeypatch.setenv("SWINGRANK_DB", str(tmp_path / "s.db"))
    rng = np.random.default_rng(3)
    idx = pd.bdate_range("2023-01-02", periods=760)
    n = len(idx)

    def walk(drift=0.0003):
        return 100 * np.exp(np.cumsum(rng.normal(drift, 0.012, n)))

    def crash(at, then):                       # steady, then −30% in 10 days, then `then` per day
        p = walk()
        p[at:at + 10] = p[at - 1] * np.linspace(0.97, 0.70, 10)
        p[at + 10:] = p[at + 9] * np.exp(np.cumsum(np.full(n - at - 10, then)))
        return p

    surv = {f"S{i}": walk() for i in range(30)}
    for i, at in enumerate((420, 460, 500, 540, 580, 620, 660)):  # survivors that crashed and bounced back
        surv[f"S{i}"] = crash(at, +0.004)
    cur = pd.DataFrame({**surv, "SPY": walk()}, index=idx)
    gone = pd.DataFrame({f"R{i}": crash(at, -0.006) for i, at in enumerate((420, 460, 500, 540, 580, 620, 660))}, index=idx)
    for i, at in enumerate((420, 460, 500, 540, 580, 620, 660)):  # delisted ~6 weeks after the crash
        gone.iloc[at + 30:, i] = np.nan
    con = storage.connect(tmp_path / "s.db")
    storage.save_bars(con, _ohlcv(cur))
    con.close()

    all_members = ",".join([*surv, *gone.columns, "X1"])     # X1: former member with no data anywhere
    hist = membership.parse("date,tickers\n2023-01-02,\"" + all_members + "\"\n"
                            "2025-12-01,\"" + ",".join(surv) + "\"\n")
    monkeypatch.setattr(membership, "load_history", lambda *a, **k: hist)
    monkeypatch.setattr(universe, "load_tiers", lambda *a, **k: {t: "sp500" for t in surv})
    monkeypatch.setattr(survivorship, "fetch_missing", lambda tickers, years, refresh: _ohlcv(gone))
    return survivorship.run(years=1.5)


def test_point_in_time_sees_the_losers_survivors_dont(world):
    cv = world["coverage"]
    assert cv["former_members"] == 8 and cv["former_found_on_yahoo"] == 7
    assert cv["former_no_data"] == ["X1"]
    pit = world["universes"]["pit500"]["events"]["oversold_deep"]
    surv = world["universes"]["surv500"]["events"]["oversold_deep"]
    assert pit["n"] > surv["n"]
    assert pit["d20"] < surv["d20"]
    assert world["bias_20d"]["oversold_deep"] > 0         # survivors flatter buying the dip
    assert survivorship.load()["window"] == world["window"]


def test_printer(world, capsys):
    from swingrank.__main__ import _print_survivorship
    _print_survivorship(world)
    out = capsys.readouterr().out
    assert "point-in-time" in out and "flatters" in out and "X1" in out
