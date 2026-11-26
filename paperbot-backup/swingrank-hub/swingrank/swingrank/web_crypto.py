"""Crypto tab: shows SwingRank Crypto's latest ranking (a separate project, ~/swingrank-hub/swingrank-crypto).

It runs on its own hourly timer and writes out/rank.json; this page only reads its files:
  out/rank.json            latest ranking
  weights/crypto.yaml      weights
  out/backtest_fwd_7d.csv  latest `backtest` run (optional)
Set SWINGRANK_CRYPTO_DIR if the project isn't at ~/swingrank-crypto.
"""
from __future__ import annotations

import json
import os
from datetime import datetime, timezone
from html import escape
from pathlib import Path

import pandas as pd
import yaml
from fastapi import HTTPException
from fastapi.responses import HTMLResponse, JSONResponse

from .web import _color, _page, _tabs, app

FACTOR_INFO = {  # label, how to show the raw value, what "better" means
    "ret_7d": ("7-day return", "pct", "higher"),
    "ret_30d": ("30-day return", "pct", "higher"),
    "ret_90d": ("90-day return", "pct", "higher"),
    "rs_btc_30d": ("30-day return vs BTC", "pct", "higher"),
    "dist_ema50": ("Distance from 50-day EMA", "pct", "higher"),
    "ema20_over_ema50": ("20-day EMA vs 50-day EMA", "pct", "higher"),
    "above_sma200": ("Distance from 200-day SMA", "pct", "higher"),
    "wallets_net": ("Watched wallets net long (+1) / short (−1)", "net", "more net long"),
    "funding_7d": ("7-day avg funding, per hour", "fund", "lower"),
    "vol_7d_vs_30d": ("7-day vs 30-day $ volume", "x", "higher"),
    "volatility_30d": ("30-day volatility, annualized", "pct", "lower"),
    "drawdown_90d": ("Below 90-day high", "pct", "closer to the high"),
}


def _dir() -> Path:
    return Path(os.path.expanduser(os.environ.get("SWINGRANK_CRYPTO_DIR", "~/swingrank-hub/swingrank-crypto")))


def _load():
    p = _dir() / "out" / "rank.json"
    try:
        data = json.loads(p.read_text())
    except FileNotFoundError:
        raise HTTPException(503, f"No crypto ranking yet: {p} not found. Run "
                                 "`.venv/bin/python -m swingrank_crypto rank` in ~/swingrank-crypto.")
    except (OSError, ValueError) as e:
        raise HTTPException(500, f"Can't read {p}: {e}")
    try:
        cfg = yaml.safe_load((_dir() / "weights" / "crypto.yaml").read_text()) or {}
    except (OSError, yaml.YAMLError):
        cfg = {"pillars": data.get("weights", {}), "factors": {}}
    return data, cfg


def _age(iso: str | None) -> tuple[str, bool]:
    try:
        t = datetime.fromisoformat(str(iso).replace("Z", "+00:00"))
        h = (datetime.now(timezone.utc) - t).total_seconds() / 3600
    except (TypeError, ValueError):
        return "?", True
    txt = f"{h * 60:.0f} min ago" if h < 1 else f"{h:.0f}h ago" if h < 48 else f"{h / 24:.0f} days ago"
    return txt, h > 3


def _header(data: dict, root: str) -> str:
    age, stale = _age(data.get("generated"))
    warn = (" · <span style='color:var(--neg);font-weight:600' title='The hourly timer may have stopped: "
            "systemctl status swingrank-crypto.timer'>stale</span>") if stale else ""
    return (_tabs("crypto", root) +
            f"<header><div><h1><a href='{root}crypto'>Swing<b>Rank</b> Crypto</a></h1>"
            f"<div class='sub'>daily close {escape(str(data.get('asof', '?'))[:10])} · {data.get('n', '?')} Coinbase perps · "
            f"updated {escape(age)}{warn}</div></div>"
            f"<nav class='nav'><a href='{root}crypto'>Rankings</a><a href='{root}crypto/weights'>Weights &amp; backtest</a></nav></header>")


def _fmt(kind: str, v) -> str:
    if v is None or (isinstance(v, float) and pd.isna(v)):
        return "—"
    v = float(v)
    return {"pct": f"{v:+.1%}", "fund": f"{v * 100:+.4f}%", "x": f"{v:.2f}×", "net": f"{v:+.2f}"}.get(kind, f"{v:.3g}")


def _pillars(data: dict, cfg: dict) -> list[str]:
    return [p for p, w in (cfg.get("pillars") or data.get("weights") or {}).items() if w]


@app.get("/crypto", response_class=HTMLResponse)
def crypto_index():
    data, cfg = _load()
    pills = _pillars(data, cfg)
    coins = sorted(data.get("coins", {}).items(), key=lambda kv: (kv[1].get("rank") is None, kv[1].get("rank") or 0))
    rows = []
    for coin, c in coins:
        strip = "".join(f"<i title='{escape(p)}: {'—' if c.get(p) is None else f'{c[p]:.0f}'}' style='{_color(c.get(p))}'></i>"
                        for p in pills)
        sc = c.get("score")
        wn, wnet = c.get("wallets_n"), c.get("r_wallets_net")
        wtxt = "—" if not wn else (f"{int(wn)} " + ("long" if wnet == 1 else "short" if wnet == -1 else "mixed"))
        price = c.get("price")
        rows.append(
            f"<tr data-q='{escape(coin.lower())}'><td class='num'>{'·' if c.get('rank') is None else int(c['rank'])}</td>"
            f"<td><a href='crypto/c/{escape(coin)}'><span class='tk'>{escape(coin)}</span></a></td>"
            f"<td class='num'><span class='score' style='{_color(sc)}'>{'—' if sc is None else f'{sc:.1f}'}</span></td>"
            f"<td class='num hm'>{'—' if price is None else f'${price:,.4g}' if price < 1 else f'${price:,.2f}'}</td>"
            f"<td class='num'>{_fmt('pct', c.get('r_ret_7d'))}</td>"
            f"<td class='num hm'>{_fmt('pct', c.get('r_ret_30d'))}</td>"
            f"<td>{escape(wtxt)}</td>"
            f"<td class='hm'><div class='strip'>{strip}</div></td></tr>")
    body = (_header(data, "") +
            "<div class='notes'>Context, not a buy signal: in the backtest only the <b>risk</b> pillar predicted next-week "
            "returns in both periods. The Rick bot logs each copy's rank here to test whether it helps.</div>"
            "<div class='bar'><input id='q' placeholder='Search coin' autocomplete='off'></div>"
            f"<div class='sub' style='margin-bottom:8px'>Pillar strip: {escape(' · '.join(pills))}. "
            "Wallets: watched Hyperliquid wallets holding the coin now.</div>"
            "<div class='panel'><table><thead><tr><th class='num'>#</th><th>Coin</th><th class='num'>Score</th>"
            "<th class='num hm'>Price</th><th class='num'>7d</th><th class='num hm'>30d</th><th>Wallets</th>"
            "<th class='hm'>Pillars</th></tr></thead><tbody id='rows'>" + "".join(rows) + "</tbody></table></div>"
            """<script>const q=document.getElementById('q');q.addEventListener('input',()=>{const t=q.value.trim().toLowerCase();
for(const r of document.querySelectorAll('#rows tr'))r.style.display=!t||r.dataset.q.includes(t)?'':'none';});</script>""")
    return _page("Crypto · SwingRank", body)


@app.get("/crypto/c/{coin}", response_class=HTMLResponse)
def crypto_coin(coin: str):
    data, cfg = _load()
    coins = data.get("coins", {})
    key = next((k for k in coins if k.lower() == coin.lower()), None)
    if key is None:
        raise HTTPException(404, f"{coin} isn't in the latest crypto ranking")
    c = coins[key]

    def bar(v):
        if v is None:
            return "<div class='track'><div class='mid'></div></div>"
        return f"<div class='track'><div class='mid'></div><div class='fill' style='left:0;width:{v:.0f}%;{_color(v)}'></div></div>"

    prows = "".join(f"<div class='row'><div>{escape(p.replace('_', ' '))}</div>{bar(c.get(p))}"
                    f"<div class='num'>{'—' if c.get(p) is None else f'{c[p]:.0f}'}</div></div>" for p in _pillars(data, cfg))
    frows = []
    for pillar, facs in (cfg.get("factors") or {}).items():
        for f, w in (facs or {}).items():
            label, kind, better = FACTOR_INFO.get(f, (f, "", "higher"))
            pct = c.get(f"p_{f}")
            frows.append(f"<div class='frow'><div class='n'><b>{escape(label)}</b>"
                         f"<span class='nm' style='max-width:none'>{escape(pillar)} · {escape(f)} · weight {w:g} · better: {escape(better)}</span></div>"
                         f"<div class='b'>{bar(pct)}</div><div class='v num' title='percentile {'' if pct is None else f'{pct:.0f}'}'>"
                         f"{_fmt(kind, c.get(f'r_{f}'))}</div></div>")
    sc, rk, price = c.get("score"), c.get("rank"), c.get("price")
    body = (_header(data, "../../") +
            f"<h2 style='font-size:22px;margin:6px 0 0'>{escape(key)}</h2><div class='kpis'>"
            f"<div class='kpi'><div>Score</div><b>{'—' if sc is None else f'{sc:.1f}'}</b></div>"
            f"<div class='kpi'><div>Rank</div><b>{'—' if rk is None else f'#{int(rk)}'}</b><span class='sub'> of {len(coins)}</span></div>"
            f"<div class='kpi'><div>Price</div><b>{'—' if price is None else f'${price:,.4g}'}</b></div>"
            f"<div class='kpi'><div>Watched wallets</div><b>{int(c.get('wallets_n') or 0)}</b>"
            f"<span class='sub'> · net {_fmt('net', c.get('r_wallets_net'))}</span></div></div>"
            f"<h2>Pillars <span class='sub'>(percentile across the {len(coins)} coins, 50 = median)</span></h2>"
            f"<div class='panel'>{prows}</div>"
            "<h2>Factors <span class='sub'>(raw value on the right, bar = percentile; missing data is skipped, not zero)</span></h2>"
            f"<div class='panel'>{''.join(frows)}</div>")
    return _page(f"{key} · SwingRank Crypto", body)


def _backtest_html() -> str:
    p = _dir() / "out" / "backtest_fwd_7d.csv"
    if not p.exists():
        return ("<div class='notes'>No backtest saved yet. In ~/swingrank-hub/swingrank-crypto run "
                "<code>.venv/bin/python -m swingrank_crypto backtest</code>.</div>")
    try:
        B = pd.read_csv(p, parse_dates=["date"]).set_index("date")
    except (OSError, ValueError) as e:
        return f"<div class='notes'>Can't read {escape(str(p))}: {escape(str(e))}</div>"
    split = pd.Timestamp("2026-01-01", tz="UTC") if B.index.tz is not None else pd.Timestamp("2026-01-01")
    parts = {"Train (to 2025)": B[B.index < split], "Held out (2026)": B[B.index >= split]}
    cols = [c for c in B.columns if c.startswith("P:") or c == "TOTAL"]
    head = "".join(f"<th class='num'>{escape(k)}</th>" for k in parts)

    def cell(v):
        if pd.isna(v):
            return "<td class='num'>—</td>"
        cls = "up" if v > 0.02 else "dn" if v < -0.02 else ""
        return f"<td class='num {cls}'>{v:+.3f}</td>"

    rows = "".join(f"<tr><td>{escape(c.replace('P:', ''))}</td>" + "".join(cell(x[c].mean()) for x in parts.values()) + "</tr>"
                   for c in cols if B[c].notna().any())
    spread = "".join(f"<td class='num'>{(x.top5.mean() - x['all'].mean()) * 100:+.2f}%</td>" for x in parts.values())
    return (f"<div class='sub' style='margin-bottom:6px'>Weekly, {len(B)} dates, from {B.index.min():%Y-%m-%d} to "
            f"{B.index.max():%Y-%m-%d} (file updated {datetime.fromtimestamp(p.stat().st_mtime):%Y-%m-%d}). IC = rank correlation "
            "of the pillar with the next 7-day return; above 0 means it worked. Smart money has no history here.</div>"
            f"<div class='panel scroll'><table><thead><tr><th>Pillar</th>{head}</tr></thead><tbody>{rows}"
            f"<tr><td><b>Top 5 vs all coins</b>, avg 7d</td>{spread}</tr></tbody></table></div>")


@app.get("/crypto/weights", response_class=HTMLResponse)
def crypto_weights():
    data, cfg = _load()
    pw = {p: w for p, w in (cfg.get("pillars") or {}).items() if w and w > 0}
    tot = sum(pw.values()) or 1
    pills = "".join(f"<div class='row'><div>{escape(p)}</div><div class='track'><div class='fill' style='left:0;"
                    f"width:{w / tot * 100:.0f}%;background:var(--accent)'></div></div><div class='num'>{w / tot:.0%}</div></div>"
                    for p, w in pw.items())
    frows = []
    for p, fs in (cfg.get("factors") or {}).items():
        ftot = sum(v for v in (fs or {}).values() if v > 0) or 1
        for f, fw in (fs or {}).items():
            eff = (pw.get(p, 0) / tot) * (fw / ftot) if fw > 0 else 0
            frows.append(f"<tr><td>{escape(p)}</td><td><b style='font-weight:600'>{escape(f)}</b>"
                         f"<span class='nm' style='max-width:none;white-space:normal'>{escape(FACTOR_INFO.get(f, (f,))[0])}</span></td>"
                         f"<td class='num'>{fw:g}</td><td class='num'>{eff:.1%}</td></tr>")
    path = _dir() / "weights" / "crypto.yaml"
    try:
        raw = path.read_text()
    except OSError:
        raw = ""
    body = (_header(data, "../") +
            f"<div class='notes'>Edit <code>{escape(str(path))}</code>. The next hourly run uses it "
            "(or run <code>python -m swingrank_crypto rank</code> now).</div>"
            "<h2>Backtest <span class='sub'>(latest saved run)</span></h2>" + _backtest_html() +
            f"<h2>Pillars</h2><div class='panel'>{pills}</div>"
            "<h2>Factors <span class='sub'>(effective = share of the total score when all data is present)</span></h2>"
            "<div class='panel'><table><thead><tr><th>Pillar</th><th>Factor</th><th class='num'>Weight</th>"
            "<th class='num'>Effective</th></tr></thead><tbody>" + "".join(frows) +
            f"</tbody></table></div><h2>Raw file</h2><pre>{escape(raw)}</pre>")
    return _page("Crypto weights · SwingRank", body)


@app.get("/api/crypto")
def api_crypto():
    data, _ = _load()
    return JSONResponse(data)
