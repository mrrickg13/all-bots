import json
import shutil
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

FIX = Path(__file__).parent / "fixtures" / "crypto"


@pytest.fixture()
def client(tmp_path, monkeypatch):
    d = tmp_path / "swingrank-crypto"
    shutil.copytree(FIX, d)
    monkeypatch.setenv("SWINGRANK_CRYPTO_DIR", str(d))
    from swingrank.web import app
    return TestClient(app), d


def test_crypto_pages_render(client):
    c, d = client
    r = c.get("/crypto")
    assert r.status_code == 200
    assert "Swing<b>Rank</b> Crypto" in r.text and "class='on'>Crypto" in r.text
    top = min(json.loads((d / "out" / "rank.json").read_text())["coins"].items(), key=lambda kv: kv[1]["rank"])[0]
    assert f"crypto/c/{top}" in r.text
    r = c.get(f"/crypto/c/{top.lower()}")
    assert r.status_code == 200 and "Factors" in r.text and "7-day return" in r.text
    r = c.get("/crypto/weights")
    assert r.status_code == 200 and "Held out (2026)" in r.text and "risk" in r.text
    assert c.get("/api/crypto").json()["n"] > 0
    assert c.get("/crypto/c/NOPE").status_code == 404


def test_crypto_missing_files(client):
    c, d = client
    (d / "out" / "rank.json").unlink()
    r = c.get("/crypto")
    assert r.status_code == 503 and "No crypto ranking yet" in r.text
