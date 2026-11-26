import time

import numpy as np
import pandas as pd
import pytest

from swingrank import backfill, paper, research, storage
from swingrank.pipeline import assemble
from swingrank.providers import demo


@pytest.fixture(scope="module")
def world(tmp_path_factory):
    import os
    db = tmp_path_factory.mktemp("r") / "r.db"
    os.environ["SWINGRANK_DB"] = str(db)
    os.environ["SWINGRANK_RESEARCH_UNIVERSE"] = "all"
    bars = demo.generate_bars()
    con = storage.connect(db)
    storage.save_bars(con, bars)
    # one "live" snapshot on the second-to-last day, with fundamentals etc.
    live_day = bars["Close"].index[-2]
    cut = {k: v.loc[:live_day] for k, v in bars.items()}
    tick = [c for c in cut["Close"].columns if c != "SPY"]
    rng = np.random.default_rng(0)
    fund = pd.DataFrame({"name": [f"{t} Inc" for t in tick], "sector": rng.choice(["Tech", "Energy", "Health"], len(tick)),
                         "roe": rng.normal(0.1, 0.1, len(tick))}, index=tick)
    trades = pd.DataFrame({"ticker": tick[:5], "insider": ["a", "b", "c", "d", "e"], "side": "P", "value_usd": 1e5})
    f, m = assemble(cut["Close"][tick], cut["Volume"][tick], cut["Close"]["SPY"], fund, trades, None, None)
    storage.save_run(con, live_day.strftime("%Y-%m-%d"), f, m, "x", False)
    hist = backfill.build_history(bars, skip_dates={live_day.strftime("%Y-%m-%d")})
    hist.to_sql("hist_factors", con, index=False)
    con.commit()
    # point-in-time events: quarterly earnings with random surprises, scattered insider buys
    from swingrank.providers import events
    days = bars["Close"].index
    rows = []
    for k, t in enumerate(tick):
        for q in range(30 + k % 40, len(days), 63):
            rows.append({"ticker": t, "ann_ts": "x", "signal_date": days[q].strftime("%Y-%m-%d"),
                         "eps_est": 1.0, "eps_act": 1.0, "surprise": float(rng.normal(0.03, 0.12))})
    events.save_earnings(con, pd.DataFrame(rows))
    ins = pd.DataFrame({"ticker": rng.choice(tick, 600), "insider": [f"p{i % 50}" for i in range(600)],
                        "side": rng.choice(["P", "S"], 600), "value_usd": rng.lognormal(11, 1, 600),
                        "filing_dt": [days[i].strftime("%Y-%m-%d") + " 10:00:00" for i in rng.integers(0, len(days), 600)],
                        "trade_date": ""})
    events.save_insider(con, ins)
    with con:
        events._set_meta(con, "insider_start", days[0].strftime("%Y-%m-%d"))
        events._set_meta(con, "insider_end", days[-1].strftime("%Y-%m-%d"))
    con.close()
    t0 = time.time()
    out = research.run()
    return out, time.time() - t0, bars


def test_backfill_shape(world):
    out, _, bars = world
    po = out["era"]["price_only"]
    assert po["days"] == len(bars["Close"]) - backfill.WINDOW - 1   # every day after the warm-up, minus the live day
    assert out["era"]["live"]["days"] == 1


def test_ic_finds_planted_momentum(world):
    out, *_ = world
    ic = {r["name"]: r for r in out["ic"]}
    assert ic["ret_3m"]["h20"]["ic"] > 0.05            # drifts persist -> momentum predicts
    assert ic["ret_3m"]["h20"]["t"] > 2
    assert ic["total"]["h20"]["n_days"] > 100
    assert "flags" in out["suggestions"] and out["suggestions"]["horizon"] == 20


def test_event_study_and_strategies(world):
    out, *_ = world
    ev = {e["key"]: e for e in out["events"]}
    assert ev["enter_top10"]["n"] > 20 and len(ev["enter_top10"]["mean_path"]) == research.PATH_DAYS
    assert ev["enter_top10"]["peak_day"] is not None
    st = {s["name"]: s for s in out["strategies"]}
    assert st["top10_hold10"]["stats"]["trades"] > 20
    assert st["top10_hold10"]["stats"]["max_drawdown"] <= 0
    assert len(st["top10_hold10"]["curve"]["dates"]) > 10
    assert st["elite_posted"]["stats"]["trades"] == 0          # no X data in history -> never trades
    assert out["movers"] and out["movers"][-1]["ticker"] == "SPY"


def test_cache_makes_second_run_fast(world):
    _, first, _ = world
    t0 = time.time()
    research.run()
    assert time.time() - t0 < first                       # price-only days come from cache


def test_paper_fills_and_stops():
    idx = pd.bdate_range("2026-01-01", periods=6)
    mk = lambda v: pd.DataFrame({"AAA": v, "SPY": [100.0] * 6}, index=idx)
    bars = {"Open": mk([10, 10, 10, 9.0, 9, 9]), "High": mk([10.2] * 6),
            "Low": mk([9.9, 9.9, 9.9, 8.5, 8.9, 8.9]), "Close": mk([10, 10, 10, 9, 9, 9])}
    day0 = idx[0].strftime("%Y-%m-%d")
    panel = {day0: pd.DataFrame({"rank": [1], "total": [90], "signals": [2], "badges": ["MI"]}, index=["AAA"])}
    s = {"label": "t", "entry": {"max_rank": 5}, "exit": {"stop": 0.08}, "max_positions": 1,
         "slippage": 0.0, "start_capital": 1000}
    res = paper.simulate(s, panel, bars)
    tr = res.trades[0]
    assert tr["entry_date"] == idx[1].strftime("%Y-%m-%d") and tr["entry_px"] == 10   # next day's open
    assert tr["reason"] == "stop" and tr["exit_px"] == pytest.approx(9.0)            # gapped below 9.2 -> open


def test_pages_and_notify(world, monkeypatch):
    out, *_ = world
    from swingrank import notify
    from swingrank.ranking import rank
    table, _, _, info = rank()
    title, body = notify.build_message(table, info, out)
    assert title.startswith("SwingRank") and "Top 5:" in body and "Paper [" in body
    sent = {}
    monkeypatch.setenv("NTFY_TOPIC", "t123")
    monkeypatch.setattr(notify.requests, "post",
                        lambda url, data, headers, timeout: sent.update(url=url, h=headers) or type("R", (), {"raise_for_status": lambda s: None})())
    assert notify.send(title, body) and sent["url"].endswith("/t123") and sent["h"]["Title"] == title
    try:
        from fastapi.testclient import TestClient
    except RuntimeError:
        return
    from swingrank.web import app
    c = TestClient(app)
    r = c.get("/tracker")
    assert r.status_code == 200 and "Paper portfolios" in r.text and "Daily top-10 cohorts" in r.text
    r = c.get("/research")
    assert r.status_code == 200 and "What predicts returns" in r.text and "data-chart" in r.text


def test_lab_walk_forward(world):
    from swingrank import lab
    out = lab.run(entries="chase_top10,pullback,base_breakout", exits="trail10,oneil", regimes="always,mrule")
    assert out["n_combos"] == 3 * 2 * 2
    assert set(out["by_exit"]) == {"trail10", "oneil"}
    with pytest.raises(LookupError):
        lab.run(entries="nope")
    assert out["periods"]["in_sample"][1] == out["periods"]["out_of_sample"][0]
    assert set(out["by_entry"]) <= set(lab.ENTRIES) and out["by_regime"]
    assert all("oos" in c for c in out["top"])
    ev = {e["key"]: e for e in research.load()["events"]}
    assert "pullback_leader" in ev and "enter_top10_bull" in ev


def test_filters_and_regime_gate():
    idx = pd.bdate_range("2026-01-01", periods=4)
    mk = lambda v, spy: pd.DataFrame({"AAA": v, "BBB": v, "SPY": spy}, index=idx)
    bars = {k: mk([10.0] * 4, [100.0] * 4) for k in ("Open", "High", "Low", "Close")}
    day0 = idx[0].strftime("%Y-%m-%d")
    panel = {day0: pd.DataFrame({"rank": [1, 2], "total": [90, 80], "signals": [0, 0], "badges": ["", ""],
                                 "extension_50dma": [0.30, 0.05]}, index=["AAA", "BBB"])}
    s = {"label": "t", "entry": {"max_rank": 5, "filters": {"extension_50dma": {"max": 0.08}}},
         "exit": {"max_days": 2}, "max_positions": 2, "slippage": 0.0, "start_capital": 1000}
    res = paper.simulate(s, panel, bars)
    held = {t["ticker"] for t in res.trades} | {p["ticker"] for p in res.open_positions}
    assert held == {"BBB"}                                  # AAA filtered out: too extended
    bars["Close"]["SPY"] = [100, 100, 100, 100]
    s2 = {**s, "regime": 2}                                 # SPY never above its 2-day SMA -> no buys
    res2 = paper.simulate(s2, panel, bars)
    assert not res2.trades and not res2.open_positions


def test_events_flow_into_research_and_lab(world):
    out, *_ = world
    ev = {e["key"]: e for e in out["events"]}
    assert ev["earnings_beat"]["n"] > 50 and ev["insider_cluster"]["n"] > 0
    assert out["era"]["events"]["earnings_rows"] > 0 and out["era"]["events"]["insider_days"] > 100
    st = {s["name"]: s for s in out["strategies"]}
    assert st["insider_momentum"]["stats"]["trades"] > 0          # insider history makes it tradable now
    assert st["top10_rank50"]["stats"]["ew_return"] is not None
    from swingrank import lab
    lb = lab.run(entries="pead,insider_cluster,canslim", exits="trail15", regimes="always")
    assert "pead" in lb["by_entry"] and "insider_cluster" in lb["by_entry"]
    assert lb["benchmarks"]["out_of_sample"]["ew"] is not None


def test_point_in_time_universe(world, monkeypatch):
    from swingrank.providers import membership, universe
    out, _, bars = world
    tick = sorted(c for c in bars["Close"].columns if c != "SPY")
    half = len(tick) // 2
    mid = bars["Close"].index[len(bars["Close"].index) // 2].strftime("%Y-%m-%d")
    first = bars["Close"].index[0].strftime("%Y-%m-%d")
    hist = membership.parse(f'date,tickers\n{first},"{",".join(tick[:half])}"\n{mid},"{",".join(tick[half:])}"\n')
    monkeypatch.setattr(membership, "load_history", lambda *a, **k: hist)
    monkeypatch.setattr(universe, "load_tiers", lambda *a, **k: {t: "sp500" for t in tick[half:]})
    res = research.run(universe="pit500")
    assert res["era"]["universe"]["mode"] == "pit500"
    early = res["events"]
    # every day's scored names must be members that day
    from swingrank import storage
    con = storage.connect(research.db_path())
    bars2 = storage.load_bars(con)
    raw, meta, era, ew = research.load_universe_panel(con, bars2, research.load_profile(), "pit500")
    con.close()
    d0 = raw.index.get_level_values(0)
    names_early = set(raw[d0 < mid].index.get_level_values(1))
    names_late = set(raw[d0 > mid].index.get_level_values(1))
    assert names_early <= set(tick[:half]) and names_late <= set(tick[half:])
    assert ew[1].notna().all()
    rob = {r["key"]: r for r in res["robustness"]}
    assert "oversold_deep" in rob
    # a broken membership download falls back to everyone instead of failing the nightly run
    def boom(*a, **k):
        raise RuntimeError("offline")
    monkeypatch.setattr(membership, "load_history", boom)
    con = storage.connect(research.db_path())
    raw2, _, era2, _ = research.load_universe_panel(con, bars2, research.load_profile(), "pit500")
    con.close()
    assert era2["universe"]["mode"] == "all" and len(raw2) > len(raw)
