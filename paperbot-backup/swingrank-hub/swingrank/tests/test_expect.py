"""Pre-earnings expectations: parsing, labelling, scoring, grading."""
import json

import numpy as np
import pandas as pd
import pytest

from swingrank import expect, storage
from swingrank.providers import chatter, events


def test_keyword_labels():
    assert expect.keyword_label("Expecting a blowout quarter, beat and raise incoming 🚀") == "beat"
    assert expect.keyword_label("They will miss and guide down, demand slowdown everywhere") == "miss"
    assert expect.keyword_label("Earnings date is Nov 5 after the close") == "neutral"
    assert expect.keyword_label("loading up", tag="bullish") == "beat"               # the poster's own tag counts
    assert expect.keyword_label("loading up", tag="bearish") == "miss"
    assert expect.keyword_label("upgrade, strong demand", tag="bullish") == "beat"


def test_crowd_score_weights_and_shrinks():
    posts = [{"source": "news", "label": "beat"}] * 3 + [{"source": "stocktwits", "label": "miss"}] * 2 \
        + [{"source": "reddit", "label": "irrelevant"}]
    s, n, by = expect.crowd_score(posts)
    assert n == 5 and by["news"]["beat"] == 3 and "reddit" not in by
    assert s == pytest.approx((3 - 1) / (4 + 2))
    assert expect.crowd_score([])[0] is None
    one, _, _ = expect.crowd_score([{"source": "news", "label": "beat"}])
    assert 0 < one < 0.5                                                        # one post can't max it out


def test_parsers():
    rss = ("<rss><channel><item><title>Acme earnings preview: analysts expect record quarter</title>"
           "<link>https://x.test/a</link><pubDate>Mon, 26 Oct 2026 14:00:00 GMT</pubDate>"
           "<source url='https://r.test'>Reuters</source></item></channel></rss>")
    n = chatter.parse_google_rss(rss, "ACME")
    assert n[0]["author"] == "Reuters" and n[0]["created"].startswith("2026-10-26")
    st = chatter.parse_stocktwits({"messages": [{"id": 1, "body": "$ACME beat coming", "created_at": "2026-10-26T10:00:00Z",
                                                 "user": {"username": "u"}, "entities": {"sentiment": {"basic": "Bullish"}}}]}, "ACME")
    assert st[0]["tag"] == "bullish"
    rd = chatter.parse_reddit({"data": {"children": [{"data": {"id": "z", "title": "ACME into earnings", "selftext": "thoughts?",
                                                                "created_utc": 1.7e9, "subreddit": "stocks", "permalink": "/r/x"}}]}}, "ACME")
    assert rd[0]["author"] == "r/stocks"
    xs = chatter.parse_x({"data": [{"id": "9", "text": "$ACME whisper is way above consensus", "author_id": "1",
                                    "created_at": "2026-10-26T01:00:00Z"}], "includes": {"users": [{"id": "1", "username": "trader"}]}}, "ACME")
    assert xs[0]["author"] == "@trader"
    assert chatter.mentions("ACME into earnings", "ACME", None) and not chatter.mentions("acme anvils", "ACME", None)


def test_straddle():
    calls = pd.DataFrame({"strike": [95, 100, 105], "bid": [6, 3, 1], "ask": [6.4, 3.2, 1.2], "lastPrice": [6, 3, 1]})
    puts = pd.DataFrame({"strike": [95, 100, 105], "bid": [1, 2.8, 6], "ask": [1.2, 3.0, 6.4], "lastPrice": [1, 3, 6]})
    assert expect.straddle_pct(calls, puts, 100.5) == pytest.approx((3.1 + 2.9) / 100.5)


def test_llm_labels_parsed(monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "k")

    class R:
        def raise_for_status(self): pass
        def json(self):
            return {"content": [{"type": "text", "text": 'Sure: {"labels": {"0": "beat", "1": "irrelevant"}, '
                                                         '"summary": "Bulls expect strong cloud growth."}'}]}
    sent = {}
    def fake_post(url, **kw):
        sent.update(kw)
        return R()
    monkeypatch.setattr(expect.requests, "post", fake_post)
    posts = [{"source": "x", "id": "1", "text": "cloud growth will crush it", "tag": ""},
             {"source": "news", "id": "2", "text": "Acme Anvils sponsors a race", "tag": ""}]
    labels, summary = expect.llm_labels(posts, "ACME", "Acme", "2026-11-05")
    assert labels == {"x:1": "beat", "news:2": "irrelevant"} and "cloud" in summary
    assert sent["json"]["model"] == expect.LLM_MODEL


def _world(tmp_path, monkeypatch):
    monkeypatch.setenv("SWINGRANK_DB", str(tmp_path / "e.db"))
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    con = storage.connect(tmp_path / "e.db")
    events.ensure(con)
    idx = pd.bdate_range("2026-01-01", "2026-12-31")
    C = pd.DataFrame({"ACME": np.linspace(100, 130, len(idx)), "SPY": np.linspace(500, 520, len(idx))}, index=idx)
    storage.save_bars(con, {"Open": C, "High": C, "Low": C, "Close": C, "Volume": C * 0 + 1e6})
    hist = [("2026-02-05", 0.10), ("2026-05-05", 0.05), ("2026-08-05", -0.02)]
    rows = [{"ticker": "ACME", "ann_ts": "x", "signal_date": d, "eps_est": 1.0, "eps_act": 1 + s, "surprise": s} for d, s in hist]
    rows.append({"ticker": "ACME", "ann_ts": "x", "signal_date": "2026-11-05", "eps_est": 1.0, "eps_act": np.nan, "surprise": np.nan})
    events.save_earnings(con, pd.DataFrame(rows))
    posts = [{"source": "news", "id": "a", "ticker": "ACME", "created": "2099-01-01T00:00:00+00:00", "author": "",
              "text": "Acme expected to beat and raise", "url": "", "tag": ""},
             {"source": "stocktwits", "id": "b", "ticker": "ACME", "created": "2099-01-01T00:00:00+00:00", "author": "",
              "text": "strong quarter coming", "url": "", "tag": "bullish"},
             {"source": "news", "id": "old", "ticker": "ACME", "created": "2026-08-06T00:00:00+00:00", "author": "",
              "text": "Acme beats Q2 estimates", "url": "", "tag": ""}]                # about the LAST report
    monkeypatch.setattr(expect, "collect_posts", lambda con, t, n, b: [dict(p) for p in posts])
    monkeypatch.setattr(expect, "estimate_revisions", lambda t: {"est_rev_7d": 0.02, "est_rev_30d": 0.03})
    monkeypatch.setattr(expect, "implied_move", lambda t, d: 0.08)
    return con


def test_run_and_grade(tmp_path, monkeypatch):
    con = _world(tmp_path, monkeypatch)
    keep = []
    f = expect.run_for(con, ["ACME"], {"ACME": "Acme Corp"}, "2026-10-28", workers=1, keep=keep)
    assert f.loc["ACME", "pre_crowd"] > 0 and f.loc["ACME", "pre_est_rev_7d"] == pytest.approx(0.02)
    r = keep[0]
    assert r["earn_date"] == "2026-11-05" and r["days_to"] == 6
    assert r["beat_rate_8q"] == pytest.approx(2 / 3) and r["hist_move"] > 0
    assert r["dropped_old"] == 1 and r["since"] == "2026-08-10" and r["crowd_n"] == 2
    assert con.execute("SELECT COUNT(*) FROM expect_posts").fetchone()[0] == 2
    assert expect.grade(con) == {"n": 0, "pending": 1}
    events.save_earnings(con, pd.DataFrame([{"ticker": "ACME", "ann_ts": "y", "signal_date": "2026-11-05",
                                             "eps_est": 1.0, "eps_act": 1.2, "surprise": 0.2}]))
    g = expect.grade(con)
    assert g["n"] == 1 and g["crowd_buckets"][0]["bucket"] == "expects beat"
    expect.print_report(keep)
    expect.print_grade(g)


def test_coverage_exempt_pillar():
    from swingrank.scoring import score
    raw = pd.DataFrame({"a": [1.0, 2.0, 3.0, 4.0], "pre": [np.nan, np.nan, 1.0, 0.0]}, index=list("WXYZ"))
    meta = pd.DataFrame({"sector": "S", "price": 50, "adv20": 1e9}, index=raw.index)
    cfg = {"pillars": {"p": 9, "e": 1}, "factors": {"p": {"a": 1}, "e": {"pre": 1}},
           "universe": {"min_coverage": 0.95}, "normalize": "universe_percentile", "min_sector_size": 1}
    t, _ = score(raw, meta, cfg, explain=False)
    assert not t.loc["W", "eligible"]                       # without the exemption W drops out (coverage 0.9)
    t, _ = score(raw, meta, {**cfg, "coverage_exempt": ["e"]}, explain=False)
    assert t["eligible"].all() and t.loc["W", "coverage"] == pytest.approx(1.0)


def test_keyword_labels_get_reread_by_claude(tmp_path, monkeypatch):
    con = _world(tmp_path, monkeypatch)
    expect.run_for(con, ["ACME"], {}, "2026-10-28", workers=1)                  # first run: keywords
    assert {r[0] for r in con.execute("SELECT labeler FROM expect_posts")} == {"keywords"}
    monkeypatch.setenv("ANTHROPIC_API_KEY", "k")
    calls = []
    def fake_llm(posts, t, n, d):
        calls.append(len(posts))
        return {f'{p["source"]}:{p["id"]}': "miss" for p in posts}, "Bears expect a soft quarter."
    monkeypatch.setattr(expect, "llm_labels", fake_llm)
    keep = []
    expect.run_for(con, ["ACME"], {}, "2026-10-29", workers=1, keep=keep)
    assert calls == [2] and keep[0]["labeler"] == "claude" and keep[0]["crowd_score"] < 0
    assert {r[0] for r in con.execute("SELECT labeler FROM expect_posts")} == {"claude"}
    keep = []
    expect.run_for(con, ["ACME"], {}, "2026-10-30", workers=1, keep=keep)       # nothing new: no new call
    assert calls == [2] and keep[0]["summary"] == "Bears expect a soft quarter."


def test_parse_llm_reply_variants():
    posts = [{"source": "x", "id": str(i)} for i in range(3)]
    for text in ('{"labels": {"0": "beat", "1": "miss", "2": "neutral"}, "summary": "s"}',
                 'Here you go:\n```json\n{"labels": {"[0]": "beat", "[1]": "miss", "[2]": "neutral"}, "summary": "s"}\n```',
                 '{"labels": ["beat", "miss", "neutral"], "summary": "s"}',
                 '{"labels": {"0": "beat", "1": "miss", "2": "neutral"}, "summary": "s is cut off here'):
        labels, summary = expect.parse_llm_reply(text, posts)
        assert labels == {"x:0": "beat", "x:1": "miss", "x:2": "neutral"}, text
        assert summary.startswith("s")
    assert expect.parse_llm_reply("I can't help with that.", posts)[0] == {}
