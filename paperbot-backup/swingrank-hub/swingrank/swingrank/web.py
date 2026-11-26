"""Dashboard. Every request re-scores the latest snapshot with the current weights file,
so editing weights/swing.yaml shows up on refresh."""
from __future__ import annotations

from html import escape

import pandas as pd
from fastapi import FastAPI, HTTPException
from fastapi.responses import HTMLResponse, JSONResponse

from .config import ConfigError, weights_path
from . import evidence
from .factors import REGISTRY
from .signals import SIGNALS, thresholds
from .ranking import rank

app = FastAPI(title="SwingRank", docs_url=None, redoc_url=None)

CSS = """
:root{--bg:#f6f7f9;--panel:#fff;--ink:#14181f;--mute:#667085;--line:#e4e7ec;--accent:#2f6fde;
--pos:#1a8f5a;--neg:#c2410c;--chip:#eef2f7;--s1:#2a78d6;--s2:#eb6834;--ref:#8a8f98;--grid:#e9ecf1}
@media (prefers-color-scheme:dark){:root{--bg:#0e1116;--panel:#161b22;--ink:#e6e8eb;--mute:#8b949e;
--line:#262c36;--accent:#6ea8ff;--pos:#3fb97f;--neg:#f08a5d;--chip:#1f2630;--s1:#3987e5;--s2:#d95926;--ref:#7d8590;--grid:#232a33}}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--ink);
font:15px/1.45 -apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,sans-serif}
a{color:inherit;text-decoration:none}main{max-width:980px;margin:0 auto;padding:16px}
header{display:flex;justify-content:space-between;align-items:baseline;gap:12px;flex-wrap:wrap;margin-bottom:12px}
h1{font-size:20px;margin:0;letter-spacing:-.01em}h1 b{color:var(--accent)}
.sub{color:var(--mute);font-size:13px}.nav a{color:var(--mute);margin-left:14px;font-size:14px}
.nav a:hover{color:var(--ink)}
.tabs{display:flex;gap:4px;margin:0 0 12px;border-bottom:1px solid var(--line)}
.tabs a{padding:7px 14px;font-size:14px;font-weight:600;color:var(--mute);border-bottom:2px solid transparent;margin-bottom:-1px}
.tabs a:hover{color:var(--ink)}.tabs a.on{color:var(--accent);border-bottom-color:var(--accent)}
.bar{display:flex;gap:8px;flex-wrap:wrap;margin:8px 0 12px}
input,select{background:var(--panel);color:var(--ink);border:1px solid var(--line);border-radius:8px;
padding:8px 10px;font:inherit}input{flex:1;min-width:140px}
.panel{background:var(--panel);border:1px solid var(--line);border-radius:12px;overflow:hidden}
table{width:100%;border-collapse:collapse}td,th{padding:9px 10px;border-bottom:1px solid var(--line);text-align:left}
th{font-size:12px;color:var(--mute);font-weight:600;text-transform:uppercase;letter-spacing:.04em}
tr:last-child td{border-bottom:0}tbody tr:hover{background:var(--chip)}
.num{text-align:right;font-variant-numeric:tabular-nums}.tk{font-weight:650}
.nm{display:block;color:var(--mute);font-size:12px;white-space:nowrap;overflow:hidden;text-overflow:ellipsis;max-width:220px}
.score{display:inline-block;min-width:44px;text-align:center;padding:3px 7px;border-radius:7px;font-weight:650;
font-variant-numeric:tabular-nums}
.up{color:var(--pos)}.dn{color:var(--neg)}
.strip{display:flex;gap:3px}.strip i{width:14px;height:14px;border-radius:3px;display:block}
.notes{background:var(--chip);border-radius:8px;padding:8px 10px;font-size:13px;color:var(--mute);margin-bottom:10px}
.kpis{display:flex;gap:10px;flex-wrap:wrap;margin:12px 0}
.kpi{background:var(--panel);border:1px solid var(--line);border-radius:12px;padding:12px 14px;min-width:120px;flex:1}
.kpi div{color:var(--mute);font-size:12px;text-transform:uppercase;letter-spacing:.04em}.kpi b{font-size:24px}
.row{display:grid;grid-template-columns:140px 1fr 48px;gap:10px;align-items:center;padding:8px 12px;border-bottom:1px solid var(--line)}
.row:last-child{border-bottom:0}.track{position:relative;height:10px;background:var(--chip);border-radius:5px}
.track .mid{position:absolute;left:50%;top:-3px;bottom:-3px;width:1px;background:var(--mute);opacity:.5}
.fill{position:absolute;top:0;bottom:0;border-radius:5px}
h2{font-size:15px;margin:20px 0 8px}code,pre{font:13px ui-monospace,SFMono-Regular,Menlo,monospace}
pre{background:var(--panel);border:1px solid var(--line);border-radius:12px;padding:12px;overflow:auto}
.frow{display:grid;grid-template-columns:minmax(0,1fr) minmax(0,1.2fr) 52px;grid-template-areas:"n b v";
gap:4px 10px;align-items:center;padding:8px 12px;border-bottom:1px solid var(--line)}
.frow:last-child{border-bottom:0}.frow .n{grid-area:n;min-width:0}.frow .b{grid-area:b}.frow .v{grid-area:v}
.frow .n b{display:block;overflow:hidden;text-overflow:ellipsis;font-weight:600}
.hide{display:none}
.scroll{overflow-x:auto}.scroll table{min-width:640px}
.grid2{display:grid;grid-template-columns:repeat(auto-fill,minmax(280px,1fr));gap:10px}
.card{background:var(--panel);border:1px solid var(--line);border-radius:12px;padding:10px 12px;position:relative}
.card h3{font-size:13px;margin:0 0 2px}.card .sub{font-size:12px}
.chart{position:relative}.chart svg{display:block;width:100%;height:auto;overflow:visible}
.tip{position:absolute;pointer-events:none;background:var(--panel);border:1px solid var(--line);border-radius:8px;
padding:6px 8px;font-size:12px;box-shadow:0 2px 8px rgba(0,0,0,.12);white-space:nowrap;display:none;z-index:2}
.legend{display:flex;gap:14px;font-size:12px;color:var(--mute);margin:4px 0 8px}
.legend i{display:inline-block;width:16px;height:0;border-top:2px solid;vertical-align:middle;margin-right:5px}
.bd.ew{color:var(--neg)}.bd{display:inline-block;min-width:18px;text-align:center;padding:1px 5px;margin:1px 2px 1px 0;border-radius:5px;font-size:11px;font-weight:700;background:var(--chip);color:var(--accent)}
.ev{padding:10px 12px;border-bottom:1px solid var(--line)}.ev:last-child{border-bottom:0}.ev .meta{color:var(--mute);font-size:12px}.ev p{margin:4px 0 0;white-space:pre-wrap;word-break:break-word}.sigrow{display:flex;gap:10px;align-items:center;padding:8px 12px;border-bottom:1px solid var(--line)}.sigrow:last-child{border-bottom:0}.sigrow .off{opacity:.35}
@media (max-width:640px){.hm{display:none}.row{grid-template-columns:96px 1fr 36px}.nm{max-width:120px}
td,th{padding:9px 6px}.strip{gap:2px}.strip i{width:9px;height:14px;border-radius:2px}
.frow{grid-template-columns:minmax(0,1fr) 52px;grid-template-areas:"n v" "b b"}.frow .nm{max-width:none}}
"""


def _page(title: str, body: str) -> HTMLResponse:
    return HTMLResponse(f"""<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>{escape(title)}</title>
<style>{CSS}</style></head><body><main>{body}</main></body></html>""")


def _color(score) -> str:
    """0–100 -> red/neutral/green, translucent so it works in both themes."""
    if score is None or pd.isna(score):
        return "background:transparent;border:1px dashed var(--line)"
    s = max(0.0, min(100.0, float(score)))
    if s >= 50:
        a = (s - 50) / 50
        return f"background:rgba(26,143,90,{0.12 + 0.6 * a:.2f})"
    a = (50 - s) / 50
    return f"background:rgba(194,65,12,{0.12 + 0.6 * a:.2f})"


def _tabs(active: str, root: str) -> str:
    """Stocks | Crypto | Upswing switcher shown on every page. `root` is the relative path back to /."""
    return (f"<nav class='tabs'><a href='{root}./' class='{'on' if active == 'stocks' else ''}'>Stocks</a>"
            f"<a href='{root}crypto' class='{'on' if active == 'crypto' else ''}'>Crypto</a>"
            f"<a href='{root}upswing' class='{'on' if active == 'upswing' else ''}'>Upswing</a></nav>")


def _header(info: dict, cfg: dict, back: bool = False) -> str:
    prefix = "../" if back else ""
    demo = " · demo data" if info.get("demo") else ""
    mk = _market()
    mtxt = ""
    if mk:
        col = {"uptrend": "var(--pos)", "pressure": "#b7791f", "correction": "var(--neg)"}.get(mk["state"], "inherit")
        mtxt = (f" · <span style='color:{col};font-weight:600' title='O&#39;Neil market direction from SPY "
                f"price and volume (distribution days, follow-through days)'>{escape(mk['text'])}</span>")
    return (_tabs("stocks", prefix) + f"<header><div><h1><a href='{prefix}./'>Swing<b>Rank</b></a></h1>"
            f"<div class='sub'>as of {escape(str(info.get('asof', '?')))} · profile "
            f"{escape(str(cfg.get('profile', '?')))}{demo}{mtxt}</div></div>"
            f"<nav class='nav'><a href='{prefix}./'>Rankings</a><a href='{prefix}tracker'>Tracker</a>"
            f"<a href='{prefix}research'>Research</a><a href='{prefix}weights'>Weights</a></nav></header>")


def _market():
    try:
        from . import market
        return market.latest()
    except Exception:
        return None


def _canslim_panel(r) -> str:
    from . import canslim
    cl = canslim.checklist(r, _market())
    ok, known = sum(1 for c in cl if c["ok"]), sum(1 for c in cl if c["ok"] is not None)
    rows = "".join(
        f"<div class='sigrow'><span class='bd{'' if c['ok'] else ' off'}'>{c['letter']}</span>"
        f"<span class='{'' if c['ok'] else 'off'}'>{escape(c['title'])}</span>"
        f"<span class='sub' style='margin-left:auto'>"
        f"{'pass' if c['ok'] else ('fail' if c['ok'] is False else 'no data')} · {escape(c['rule'])}</span></div>"
        for c in cl)
    bo = canslim.breakout_today(r)
    note = ("<div class='notes'>At a CAN SLIM buy point today: base breakout on volume by a leader.</div>"
            if bo else "")
    return (f"<h2>CAN SLIM <span class='sub'>({ok} of {known} with data · O'Neil checklist, not part of the score)"
            f"</span></h2>{note}<div class='panel'>{rows}</div>")


def _expect_panel(tk: str) -> str:
    """Pre-earnings expectations for a stock that reports soon (latest research run)."""
    import json as _json
    from . import storage
    from .config import db_path
    try:
        con = storage.connect(db_path())
        row = con.execute("SELECT * FROM expectations WHERE ticker=? ORDER BY asof DESC LIMIT 1", (tk,)).fetchone()
        cols = [d[0] for d in con.execute("SELECT * FROM expectations LIMIT 0").description] if row else []
        posts = con.execute("SELECT source, created, text, url, label FROM expect_posts WHERE ticker=? "
                            "AND label IN ('beat','miss') ORDER BY created DESC LIMIT 8", (tk,)).fetchall()
        con.close()
    except Exception:
        return ""
    if not row:
        return ""
    r = dict(zip(cols, row))
    if r.get("earn_date") and str(r["earn_date"]) < str(r["asof"]):
        return ""                                   # already reported
    pc = lambda x: "—" if x is None else f"{x:+.1%}"
    pp = lambda x: "—" if x is None else f"{x:.0%}"
    cs = r.get("crowd_score")
    lean = "—" if cs is None else ("expects a beat" if cs > 0.1 else "expects a miss" if cs < -0.1 else "no clear lean")
    col = "var(--pos)" if cs and cs > 0.1 else ("var(--neg)" if cs and cs < -0.1 else "inherit")
    src = _json.loads(r.get("by_source") or "{}")
    src_txt = " · ".join(f"{escape(k)} {v['beat']}↑ {v['miss']}↓ {v['neutral']}·" for k, v in src.items()) or "no posts found"
    items = "".join(
        f"<div class='ev'><div class='meta'><b style='color:{'var(--pos)' if lab == 'beat' else 'var(--neg)'}'>{lab}</b> · "
        f"{escape(s)} · {escape(str(c)[:10])}</div><p>"
        + (f"<a href='{escape(u)}' target='_blank' rel='noopener'>{escape(t[:220])}</a>" if u else escape(t[:220]))
        + "</p></div>" for s, c, t, u, lab in posts)
    return (f"<h2>Before the report <span class='sub'>({escape(str(r.get('earn_date')))}, "
            f"in {r.get('days_to')} business days · experiment, graded after each report)</span></h2>"
            "<div class='kpis'>"
            f"<div class='kpi'><div>Crowd</div><b style='color:{col}'>{'—' if cs is None else f'{cs:+.2f}'}</b>"
            f"<span class='sub'>{lean}, {r.get('crowd_n') or 0} posts</span></div>"
            f"<div class='kpi'><div>Estimates, 7d</div><b>{pc(r.get('est_rev_7d'))}</b></div>"
            f"<div class='kpi'><div>Beat history</div><b>{pp(r.get('beat_rate_8q'))}</b>"
            f"<span class='sub'>of last {r.get('n_hist') or 0}</span></div>"
            f"<div class='kpi'><div>Options price in</div><b>±{pp(r.get('implied_move'))}</b>"
            f"<span class='sub'>usual ±{pp(r.get('hist_move'))}</span></div></div>"
            + (f"<div class='notes'>{escape(r['summary'])}</div>" if r.get("summary") else "")
            + f"<div class='sub' style='margin:4px 0 6px'>{src_txt} (read by {escape(str(r.get('labeler')))})</div>"
            + (f"<div class='panel'>{items}</div>" if items else ""))


def _load():
    try:
        return rank()
    except LookupError as e:
        raise HTTPException(503, str(e))
    except ConfigError as e:
        raise HTTPException(500, f"weights file error: {e}")


EARN_WARN_DAYS = 10


def _bo_chip(r) -> str:
    from . import canslim
    return ("<span class='bd' style='color:var(--pos)' title='CAN SLIM buy point today: 0–5% past a sound "
            "base high on 1.5× volume, RS ≥ 80'>BO</span>") if canslim.breakout_today(r) else ""


def _dte_txt(d) -> str:
    return "—" if d is None or pd.isna(d) else ("now" if d <= 0 else f"{int(d)} days")


def _net_txt(n) -> str:
    return "—" if n is None or pd.isna(n) else f"{int(n):+d}"


def _earn_chip(r) -> str:
    d = r.get("days_to_earnings")
    if d is None or pd.isna(d) or d > EARN_WARN_DAYS:
        return ""
    d = int(d)
    when = "tonight/tomorrow" if d <= 0 else f"in {d} business day{'s' if d != 1 else ''}"
    return f"<span class='bd ew' title='Earnings {when} — a gap either way is likely'>E{d}</span>"


@app.get("/healthz")
def healthz():
    return {"ok": True}


@app.get("/", response_class=HTMLResponse)
def index():
    table, _, cfg, info = _load()
    pillars = [c for c in table.columns if c.startswith("pillar_")]
    sectors = sorted(s for s in table.sector.dropna().unique())
    rows = []
    for tk, r in table.iterrows():
        ranked = pd.notna(r["rank"])
        d = r.get("rank_chg")
        dtxt = "" if d is None or pd.isna(d) or d == 0 else (
            f"<span class='up'>▲{int(d)}</span>" if d > 0 else f"<span class='dn'>▼{int(-d)}</span>")
        strip = "".join(f"<i title='{p[7:]}: {'—' if pd.isna(r[p]) else f'{r[p]:.0f}'}' "
                        f"style='{_color(r[p])}'></i>" for p in pillars)
        total = "—" if pd.isna(r.total) else f"{r.total:.1f}"
        badges = "".join(f"<span class='bd' title='{escape(lbl)}'>{b}</span>"
                         for (_, b, lbl, *_ ) in SIGNALS if b in str(r.get('badges') or '')) + _earn_chip(r) + _bo_chip(r)
        rows.append(
            f"<tr class='{'' if ranked else 'unr hide'}' data-s='{escape(str(r.sector or ''))}' "
            f"data-n='{int(r.get('signals', 0) or 0)}' data-b='{escape(str(r.get('badges') or ''))}' "
            f"data-q='{escape((tk + ' ' + str(r.get('name') or '')).lower())}'>"
            f"<td class='num'>{int(r['rank']) if ranked else '·'}</td>"
            f"<td><a href='t/{escape(tk)}'><span class='tk'>{escape(tk)}</span>"
            f"<span class='nm'>{escape(str(r.get('name') or ''))}</span></a></td>"
            f"<td class='num'><span class='score' style='{_color(r.total)}'>{total}</span></td>"
            f"<td class='num'>{dtxt}</td>"
            f"<td>{badges}</td>"
            f"<td class='hm'>{escape(str(r.sector or ''))}</td>"
            f"<td class='hm'><div class='strip'>{strip}</div></td></tr>")
    notes = f"<div class='notes'>Run notes: {escape(info['notes'])}</div>" if info.get("notes") else ""
    legend = " · ".join(p[7:].replace("_", " ") for p in pillars)
    body = (_header(info, cfg) + notes +
            "<div class='bar'><input id='q' placeholder='Search ticker or name' autocomplete='off'>"
            "<select id='sec'><option value=''>All sectors</option>" +
            "".join(f"<option>{escape(s)}</option>" for s in sectors) +
            "</select><select id='unr'><option value=''>Ranked only</option>"
            "<option value='1'>Include unranked</option></select>"
            "<select id='min'><option value='0'>Any signals</option><option value='1'>1+ signals</option>"
            "<option value='2'>2+ signals</option><option value='3'>3+ signals</option>"
            "<option value='4'>4+ signals</option></select>"
            "<select id='need'><option value=''>Must include…</option>" +
            "".join(f"<option value='{b}'>{b} · {escape(lbl)}</option>" for (_, b, lbl, *_ ) in SIGNALS) +
            "</select></div>"
            f"<div class='sub' style='margin-bottom:8px'>{int(table['rank'].notna().sum())} ranked. "
            f"Pillar strip: {escape(legend)}. Signals: " +
            " ".join(f"<span class='bd'>{b}</span>{escape(lbl)}" for (_, b, lbl, *_ ) in SIGNALS) + "</div>"
            "<div class='panel'><table><thead><tr><th class='num'>#</th><th>Ticker</th>"
            "<th class='num'>Score</th><th class='num'>Δ</th><th>Signals</th><th class='hm'>Sector</th><th class='hm'>Pillars</th>"
            "</tr></thead><tbody id='rows'>" + "".join(rows) + "</tbody></table></div>"
            """<script>
const $=id=>document.getElementById(id),q=$('q'),sec=$('sec'),unr=$('unr'),mn=$('min'),nd=$('need');
function f(){const t=q.value.trim().toLowerCase(),s=sec.value,u=unr.value,m=+mn.value,n=nd.value;
for(const r of document.querySelectorAll('#rows tr')){
 const ok=(!t||r.dataset.q.includes(t))&&(!s||r.dataset.s===s)&&(u||!r.classList.contains('unr'))
   &&(+r.dataset.n>=m)&&(!n||r.dataset.b.includes(n));
 r.style.display=ok?'':'none';}}
[q,sec,unr,mn,nd].forEach(e=>e.addEventListener('input',f));f();
</script>""")
    return _page("SwingRank", body)


@app.get("/t/{ticker}", response_class=HTMLResponse)
def ticker_page(ticker: str):
    table, contrib, cfg, info = _load()
    tk = ticker.upper()
    if tk not in table.index:
        raise HTTPException(404, f"{tk} not in latest snapshot")
    r = table.loc[tk]
    c = contrib[contrib.ticker == tk].copy()
    pillars = [p for p in table.columns if p.startswith("pillar_")]

    def bar(v):
        if pd.isna(v):
            return "<div class='track'><div class='mid'></div></div>"
        return (f"<div class='track'><div class='mid'></div><div class='fill' "
                f"style='left:0;width:{v:.0f}%;{_color(v)}'></div></div>")

    prows = "".join(
        f"<div class='row'><div>{escape(p[7:].replace('_', ' '))}</div>{bar(r[p])}"
        f"<div class='num'>{'—' if pd.isna(r[p]) else f'{r[p]:.0f}'}</div></div>" for p in pillars)

    c = c.reindex(c.contribution.abs().sort_values(ascending=False).index)
    maxc = max(1.0, c.contribution.abs().max())
    frows = []
    for _, x in c.iterrows():
        desc = REGISTRY[x.factor].description
        if pd.isna(x.score):
            viz = "<div class='sub'>no data — weight redistributed</div>"
            val = "—"
        else:
            w = abs(x.contribution) / maxc * 50
            side = f"left:50%;width:{w:.1f}%" if x.contribution >= 0 else f"left:{50 - w:.1f}%;width:{w:.1f}%"
            col = "var(--pos)" if x.contribution >= 0 else "var(--neg)"
            viz = (f"<div class='track'><div class='mid'></div><div class='fill' "
                   f"style='{side};background:{col}'></div></div>")
            val = f"{x.contribution:+.1f}"
        raw = "—" if pd.isna(x.raw) else (f"{x.raw:,.0f}" if abs(x.raw) >= 1000 else f"{x.raw:.3g}")
        sc = "" if pd.isna(x.score) else f" · pct {x.score:.0f} · wt {x.eff_weight:.0%}"
        frows.append(f"<div class='frow'><div class='n'><b>{escape(x.factor)}</b>"
                     f"<span class='nm' title='{escape(desc)}'>{escape(x.pillar)} · raw {raw}{sc}</span></div>"
                     f"<div class='b'>{viz}</div><div class='v num'>{val}</div></div>")

    th = thresholds(cfg)
    srows = "".join(
        f"<div class='sigrow'><span class='bd{'' if r.get(f'sig_{k}') else ' off'}'>{b}</span>"
        f"<span class='{'' if r.get(f'sig_{k}') else 'off'}'>{escape(lbl)}</span>"
        f"<span class='sub' style='margin-left:auto'>{'yes' if r.get(f'sig_{k}') else 'no'} · needs ≥ {th[tk_]:g}</span></div>"
        for (k, b, lbl, _kind, _col, tk_) in SIGNALS)
    asof = str(info.get("asof"))
    posts = evidence.x_posts(tk, asof)
    ev = []
    for _, p in posts.iterrows():
        url = f"https://x.com/{escape(p.author)}/status/{escape(str(p.id))}"
        ev.append(f"<div class='ev'><div class='meta'><a href='{url}' target='_blank' rel='noopener'>"
                  f"<b>@{escape(p.author)}</b></a> · {escape(str(p.created_at)[:16].replace('T', ' '))} UTC</div>"
                  f"<p>{escape(str(p.text))}</p></div>")
    trades = evidence.congress_trades(tk, asof)
    for _, t in trades.iterrows():
        amt = "" if pd.isna(t.amount_low) else f" · ${t.amount_low:,.0f}–${t.amount_high:,.0f}"
        ev.append(f"<div class='ev'><div class='meta'><b>{escape(str(t.politician_name))}</b> "
                  f"({escape(str(t.party or '?'))}, {escape(str(t.chamber or ''))}) · traded "
                  f"{escape(str(t.transaction_date))}, disclosed {escape(str(t.disclosure_date))}</div>"
                  f"<p>{escape(str(t.trade_type))}{amt}</p></div>")
    ev_html = "".join(ev) or "<div class='ev sub'>No elite-trader posts (7 days) or congressional trades (30 days) on record.</div>"

    rk = "—" if pd.isna(r["rank"]) else f"#{int(r['rank'])}"
    d = r.get("rank_chg")
    dtxt = "" if d is None or pd.isna(d) or d == 0 else (f" ▲{int(d)}" if d > 0 else f" ▼{int(-d)}")
    price = "—" if pd.isna(r.get("price")) else f"${r['price']:,.2f}"
    body = (_header(info, cfg, back=True) +
            f"<h2 style='font-size:22px;margin:6px 0 0'>{escape(tk)} <span class='sub' style='font-size:15px'>"
            f"{escape(str(r.get('name') or ''))} · {escape(str(r.get('sector') or '?'))}</span></h2>"
            "<div class='kpis'>"
            f"<div class='kpi'><div>Score</div><b>{'—' if pd.isna(r.total) else f'{r.total:.1f}'}</b></div>"
            f"<div class='kpi'><div>Rank</div><b>{rk}</b><span class='sub'>{dtxt}</span></div>"
            f"<div class='kpi'><div>Coverage</div><b>{r.coverage:.0%}</b></div>"
            f"<div class='kpi'><div>Price</div><b>{price}</b></div>"
            f"<div class='kpi'><div>Next earnings</div><b>{_dte_txt(r.get('days_to_earnings'))}</b></div>"
            f"<div class='kpi'><div>Analysts, 30d</div><b>{_net_txt(r.get('analyst_net_30d'))}</b>"
            "<span class='sub'>up − down</span></div></div>"
            f"<h2>Signals <span class='sub'>({int(r.get('signals', 0) or 0)} of {len(SIGNALS)})</span></h2>"
            f"<div class='panel'>{srows}</div>" + _expect_panel(tk) + _canslim_panel(r) +
            f"<h2>Evidence <span class='sub'>(elite-trader posts and congressional trades)</span></h2>"
            f"<div class='panel'>{ev_html}</div>"
            f"<h2>Pillars <span class='sub'>(percentile, 50 = sector median)</span></h2>"
            f"<div class='panel'>{prows}</div>"
            f"<h2>What's driving it <span class='sub'>(points vs. a neutral 50)</span></h2>"
            f"<div class='panel'>{''.join(frows)}</div>")
    return _page(f"{tk} · SwingRank", body)


@app.get("/weights", response_class=HTMLResponse)
def weights_page():
    table, _, cfg, info = _load()
    pw = {p: w for p, w in cfg["pillars"].items() if w > 0}
    tot = sum(pw.values()) or 1
    rows = []
    for p, w in cfg["pillars"].items():
        fs = cfg["factors"].get(p) or {}
        ftot = sum(v for v in fs.values() if v > 0) or 1
        for f, fw in fs.items():
            eff = (w / tot) * (fw / ftot) if w > 0 and fw > 0 else 0
            rows.append(f"<tr><td>{escape(p)}</td><td><b style='font-weight:600'>{escape(f)}</b>"
                        f"<span class='nm' style='max-width:none;white-space:normal'>"
                        f"{escape(REGISTRY[f].description)}</span></td>"
                        f"<td class='num'>{fw:g}</td><td class='num'>{eff:.1%}</td></tr>")
    pills = "".join(f"<div class='row'><div>{escape(p)}</div>"
                    f"<div class='track'><div class='fill' style='left:0;width:{w / tot * 100:.0f}%;"
                    f"background:var(--accent)'></div></div><div class='num'>{w / tot:.0%}</div></div>"
                    for p, w in pw.items())
    path = weights_path()
    try:
        raw_yaml = path.read_text()
    except OSError:
        raw_yaml = ""
    body = (_header(info, cfg) +
            f"<div class='notes'>Edit <code>{escape(str(path))}</code> and refresh — "
            "scores recompute from the saved snapshot, no rerun needed.</div>"
            f"<h2>Pillars</h2><div class='panel'>{pills}</div>"
            "<h2>Factors <span class='sub'>(effective = share of the total score when all data is present)</span></h2>"
            "<div class='panel'><table><thead><tr><th>Pillar</th><th>Factor</th><th class='num'>Weight</th>"
            "<th class='num'>Effective</th></tr></thead><tbody>" + "".join(rows) +
            f"</tbody></table></div><h2>Raw file</h2><pre>{escape(raw_yaml)}</pre>")
    return _page("Weights · SwingRank", body)


@app.get("/api/rankings")
def api_rankings(limit: int = 100):
    table, _, _, info = _load()
    tb = table[table["rank"].notna()].head(limit).reset_index()
    tb = tb.astype(object).where(tb.notna(), None)
    return JSONResponse({"asof": info.get("asof"), "rows": tb.to_dict(orient="records")})


@app.get("/api/ticker/{ticker}")
def api_ticker(ticker: str):
    table, contrib, _, info = _load()
    tk = ticker.upper()
    if tk not in table.index:
        raise HTTPException(404, "not found")
    c = contrib[contrib.ticker == tk].drop(columns="ticker")
    row = table.loc[tk].astype(object).where(table.loc[tk].notna(), None).to_dict()
    c = c.astype(object).where(c.notna(), None)
    return {"asof": info.get("asof"), "ticker": tk, "summary": row, "factors": c.to_dict(orient="records")}


# ------------------------------------------------------------------ score lookup for other bots
# stock-copy calls this when it opens a paper trade, to tag the trade with where the stock
# ranked that day. Read-only; one scored day is cached until the weights file changes.
_SCORE_CACHE: dict = {}
_SCORE_RAW = ("earnings_surprise", "days_since_earnings", "extension_50dma", "rsi_14", "insider_cluster_30d")


def _scored_day(asof: str):
    import os
    from . import buckets, storage
    from .config import db_path
    key = (asof, os.path.getmtime(weights_path()) if weights_path().exists() else 0)
    if key not in _SCORE_CACHE:
        table, _, cfg, _ = rank(asof, with_delta=False)
        t = buckets.annotate(table, cfg)
        con = storage.connect(db_path())
        try:
            raw, _ = storage.load_snapshot(con, asof)
        finally:
            con.close()
        for c in _SCORE_RAW:
            if c in raw.columns and c not in t.columns:
                t[c] = raw[c].reindex(t.index)
        if len(_SCORE_CACHE) >= 4:
            _SCORE_CACHE.clear()
        _SCORE_CACHE[key] = t
    return _SCORE_CACHE[key]


def _clean(v):
    if v is None:
        return None
    try:
        if pd.isna(v):
            return None
    except (TypeError, ValueError):
        pass
    if hasattr(v, "item"):
        v = v.item()
    return round(v, 4) if isinstance(v, float) else v


@app.get("/api/score/{ticker}")
def api_score(ticker: str, date: str | None = None):
    """Where TICKER ranked on the last snapshot on/before DATE (default: latest).
    200 with bucket='unranked' when the stock isn't in SwingRank's universe; 404 when no
    snapshot exists that early."""
    from datetime import date as _date
    from . import buckets, storage
    from .config import db_path
    req = (date or _date.today().isoformat())[:10]
    try:
        _date.fromisoformat(req)
    except ValueError:
        raise HTTPException(400, "date must be YYYY-MM-DD")
    con = storage.connect(db_path())
    try:
        days = [d for d in storage.run_dates(con) if d <= req]
    finally:
        con.close()
    if not days:
        raise HTTPException(404, f"no SwingRank snapshot on or before {req}")
    asof = days[0]
    try:
        t = _scored_day(asof)
    except ConfigError as e:
        raise HTTPException(500, f"weights file error: {e}")
    hit = next((c for c in buckets.norm_ticker(ticker) if c in t.index), None)
    base = {"ok": True, "ticker": ticker.upper(), "asof": asof, "requested": req,
            "age_days": (_date.fromisoformat(req) - _date.fromisoformat(asof)).days,
            "n_scored": int(t["total"].notna().sum()), "n_ranked": int(t["rank"].notna().sum())}
    if hit is None or pd.isna(t.loc[hit, "total"]):
        return {**base, "in_universe": hit is not None, "bucket": buckets.UNRANKED,
                "bucket_ex_sm": buckets.UNRANKED}
    r = t.loc[hit]
    return {**base, "in_universe": True, "sr_ticker": hit,
            "bucket": r["bucket"], "pct": _clean(r["pct"]), "total": _clean(r["total"]),
            "rank": _clean(r["rank"]), "eligible": bool(r.get("eligible", False)),
            "bucket_ex_sm": r["bucket_ex_sm"], "pct_ex_sm": _clean(r["pct_ex_sm"]),
            "total_ex_sm": _clean(r["total_ex_sm"]),
            "signals": _clean(r.get("signals")), "badges": r.get("badges") or "",
            "sector": _clean(r.get("sector")),
            "pillars": {c[7:]: _clean(r[c]) for c in t.columns if c.startswith("pillar_")},
            **{c: _clean(r.get(c)) for c in _SCORE_RAW}}


from . import web_research  # noqa: E402,F401  (registers /tracker and /research)
from . import web_crypto  # noqa: E402,F401  (registers /crypto: SwingRank Crypto)
from . import web_upswing  # noqa: E402,F401  (registers /upswing: did the score come before the run-up?)
