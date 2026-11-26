import pandas as pd

from swingrank import storage
from swingrank.factors import compute_x_factors
from swingrank.providers import xposts


def test_load_handles(tmp_path):
    f = tmp_path / "a.yaml"
    f.write_text("accounts:\n  - {name: A, handle: '@MarkMinervini'}\n  - {name: B, handle: null}\n"
                 "  - {name: C, handle: alphatrends}\n")
    assert xposts.load_handles(f) == ["alphatrends", "markminervini"]


def test_cashtags_from_entities_or_text():
    assert xposts._cashtags({"entities": {"cashtags": [{"tag": "nvda"}, {"tag": "BRK.B"}]}}) == ["BRK-B", "NVDA"]
    assert xposts._cashtags({"text": "Watching $ANF and $celh, not $5 bills"}) == ["ANF", "CELH"]


class Resp:
    def __init__(self, data, status=200):
        self._d, self.status_code, self.headers, self.text = data, status, {}, ""

    def json(self):
        return self._d

    def raise_for_status(self):
        pass


def test_sync_resolves_once_reads_incrementally_and_respects_budget(tmp_path, monkeypatch):
    calls = []

    def fake_get(self, url, params=None, timeout=None):
        calls.append((url, dict(params)))
        if url.endswith("/users/by"):
            return Resp({"data": [{"id": "1", "username": "TraderA", "name": "Trader A",
                                   "description": "bio", "public_metrics": {"followers_count": 10}}]})
        return Resp({"data": [{"id": "105", "text": "Long $NVDA", "created_at": "2026-10-24T14:00:00Z",
                               "entities": {"cashtags": [{"tag": "NVDA"}]}},
                              {"id": "104", "text": "no tickers", "created_at": "2026-10-23T14:00:00Z"}],
                     "meta": {"result_count": 2}})

    monkeypatch.setattr(xposts.requests.Session, "get", fake_get)
    con = storage.connect(tmp_path / "t.db")
    st = xposts.sync(con, "tok", ["tradera", "ghost"], max_posts=50)
    assert st["posts_read"] == 2 and st["missing"] == ["ghost"]
    tl = [p for u, p in calls if "/tweets" in u][0]
    assert tl["exclude"] == "retweets,replies" and "start_time" in tl

    calls.clear()
    xposts.sync(con, "tok", ["tradera", "ghost"], max_posts=50)
    assert not any(u.endswith("/users/by") and "tradera" in p["usernames"] for u, p in calls)  # cached
    assert [p for u, p in calls if "/tweets" in u][0]["since_id"] == "105"

    m = xposts.load_mentions(con, "2026-10-24")
    assert list(m.ticker) == ["NVDA"]
    assert xposts.last_sync_ok(con, pd.Timestamp.now(tz="UTC").strftime("%Y-%m-%d"))


def test_x_factors():
    m = pd.DataFrame({"author": ["a", "b", "a"], "ticker": ["NVDA", "NVDA", "NVDA"]})
    f = compute_x_factors(m, ["NVDA", "AAPL"])
    assert f.loc["NVDA", "elite_mentions_7d"] == 2 and f.loc["AAPL", "elite_mentions_7d"] == 0
    assert compute_x_factors(None, ["NVDA"]).isna().all().all()
