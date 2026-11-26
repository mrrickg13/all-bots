import os

import pandas as pd
import pytest

from swingrank import signals, storage


def test_signals_thresholds_and_badges():
    table = pd.DataFrame({"pillar_momentum": [85, 40, None], "pillar_revisions": [75, 90, 10]},
                         index=["A", "B", "C"])
    raw = pd.DataFrame({"insider_cluster_30d": [2, 0, 1], "elite_mentions_7d": [1, 0, None]},
                       index=table.index)                       # no congress column at all
    s = signals.compute(table, raw, {"confluence": {"insider_buyers_min": 2}})
    assert s.loc["A", "badges"] == "MRIX" and s.loc["A", "signals"] == 4
    assert s.loc["B", "badges"] == "R"
    assert s.loc["C", "badges"] == ""                           # 1 insider < custom min 2; NaN = no
    assert not s.sig_congress.any()


@pytest.fixture()
def demo_db(tmp_path, monkeypatch):
    db = tmp_path / "demo.db"
    monkeypatch.setenv("SWINGRANK_DB", str(db))
    from swingrank.pipeline import run
    asof = run(demo=True)
    con = storage.connect(db)
    from swingrank.providers import congress, xposts
    con.executescript(xposts.SCHEMA + congress.SCHEMA)
    raw, _ = storage.load_snapshot(con, asof)
    tk = raw.index[0]
    con.execute("INSERT INTO x_posts VALUES ('99','markminervini',?, ?, 'Strong close on $' || ?)",
                (f"{asof}T15:00:00Z", tk, tk))
    con.execute("INSERT INTO congress_trades VALUES (1,9,'Ann Lee','D','House',?, 'Buy','Self',1001,15000,?,?)",
                (tk, asof, asof))
    con.commit()
    return tk


def test_dashboard_renders_signals_and_evidence(demo_db):
    try:
        from fastapi.testclient import TestClient
    except RuntimeError as e:        # test client needs httpx/httpx2 (dev-only dependency)
        pytest.skip(str(e).splitlines()[0])
    from swingrank.web import app
    c = TestClient(app)
    home = c.get("/")
    assert home.status_code == 200 and "2+ signals" in home.text and "class='bd'" in home.text
    page = c.get(f"/t/{demo_db}")
    assert page.status_code == 200
    assert "@markminervini" in page.text and "Ann Lee" in page.text and "Signals" in page.text
    api = c.get("/api/rankings?limit=5").json()
    assert "badges" in api["rows"][0]
