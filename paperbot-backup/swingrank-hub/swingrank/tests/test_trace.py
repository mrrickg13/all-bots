"""trace: find the run, list what fired first, base rates."""
import numpy as np
import pandas as pd

from swingrank import storage, trace
from swingrank.providers import events


def _ohlcv(C):
    return {"Open": C.copy(), "High": C * 1.01, "Low": C * 0.99, "Close": C,
            "Volume": pd.DataFrame(1e6, index=C.index, columns=C.columns)}


def test_trace_finds_run_and_lead_events(tmp_path, monkeypatch):
    monkeypatch.setenv("SWINGRANK_DB", str(tmp_path / "t.db"))
    rng = np.random.default_rng(1)
    idx = pd.bdate_range("2025-01-01", periods=400)
    C = pd.DataFrame(100 * np.exp(np.cumsum(rng.normal(0, 0.01, (400, 20)), axis=0)), index=idx,
                     columns=[f"T{i}" for i in range(19)] + ["SPY"])
    run_at = 388
    C.iloc[:run_at, 0] = 100.0
    C.iloc[run_at:, 0] = np.linspace(100, 130, 400 - run_at)          # +30% run in the last 12 days
    bars = _ohlcv(C)
    bars["Volume"].iloc[run_at + 1, 0] = 3e6
    con = storage.connect(tmp_path / "t.db")
    storage.save_bars(con, bars)
    d = lambda i: idx[i].strftime("%Y-%m-%d")
    events.save_earnings(con, pd.DataFrame({"ticker": ["T0"], "ann_ts": ["x"], "signal_date": [d(run_at - 3)],
                                            "eps_est": [1.0], "eps_act": [1.3], "surprise": [0.30]}))
    a = events.parse_analyst(pd.DataFrame({"GradeDate": [idx[run_at + 2]], "Firm": ["BigBank"], "ToGrade": ["Buy"],
                                           "FromGrade": ["Hold"], "Action": ["up"]}).set_index("GradeDate"), "T0")
    events.save_analyst(con, a)
    con.close()
    out = trace.run(["T0", "T5", "NOPE"], days=22, with_ranks=False)
    t0 = out["traced"][0]
    assert t0["gain"] > 0.25 and t0["start"] == idx[run_at]
    kinds = {(x["kind"], x["phase"]) for x in t0["timeline"]}
    assert ("earnings", "before") in kinds and ("analyst_up", "during") in kinds
    assert any(k == "vol_up_2x" for k, _ in kinds)
    assert out["traced"][2]["error"] == "no bars"
    b = {x["key"]: x for x in out["base"]}
    assert b["earn_big_beat"]["movers_before"] == 1
    assert b["reclaim_50"]["movers_during"] == 1 and b["reclaim_50"]["movers_before"] == 0   # T5 had no run
    assert 0 <= out["uncond_p_big"] < 1
    trace.print_report(out)
