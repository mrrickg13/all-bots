"""Tracker and Research pages. They read data/research.json, which the nightly job writes
(`python -m swingrank research`), so these pages load instantly."""
from __future__ import annotations

import json
from html import escape

from fastapi.responses import HTMLResponse

from . import lab, research
from .config import load_profile
from .web import _header, _page, app

NO_DATA = ("<div class='notes'>No research yet. On the Pi run "
           "<code>python -m swingrank backfill</code> once, then <code>python -m swingrank research</code> "
           "(the nightly job does the research step automatically after that).</div>")


def _pct(x, signed=True, digits=1) -> str:
    if x is None:
        return "—"
    return f"{x:+.{digits}%}" if signed else f"{x:.{digits}%}"


def _cls(x) -> str:
    return "" if x is None else ("up" if x > 0 else "dn" if x < 0 else "")


def _peak(e: dict) -> str:
    pk = e.get("peak_day")
    if not pk:
        return "—"
    return f"{pk}+" if pk >= len(e.get("mean_path") or []) else str(pk)   # still rising at the window's end


def _num(x, fmt="{:.2f}") -> str:
    return "—" if x is None else fmt.format(x)


# ------------------------------------------------------------------ chart

def line_chart(series: list[dict], labels: list[str], *, fmt: str = "pct", ref: float | None = None,
               marker: int | None = None, w: int = 320, h: int = 130) -> str:
    """series: [{name, values, color (css var), dash}]. Inline SVG + hover crosshair."""
    vals = [v for s in series for v in s["values"] if v is not None]
    if not vals or len(labels) < 2:
        return "<div class='sub'>not enough data yet</div>"
    lo, hi = min(vals), max(vals)
    if ref is not None:
        lo, hi = min(lo, ref), max(hi, ref)
    pad = (hi - lo) * 0.08 or abs(hi) * 0.05 or 1
    lo, hi = lo - pad, hi + pad
    L, R, T, B = 40, 6, 6, 16
    n = len(labels)
    X = lambda i: L + (w - L - R) * i / (n - 1)
    Y = lambda v: T + (h - T - B) * (1 - (v - lo) / (hi - lo))
    f = (lambda v: f"{v:+.1%}") if fmt == "pct" else (lambda v: f"{v:.0f}")
    parts = []
    for k in range(3):                                   # recessive grid + 3 y labels
        v = lo + (hi - lo) * (k + 0.5) / 3
        y = Y(v)
        parts.append(f"<line x1='{L}' x2='{w - R}' y1='{y:.1f}' y2='{y:.1f}' stroke='var(--grid)' stroke-width='1'/>"
                     f"<text x='{L - 4}' y='{y + 3:.1f}' text-anchor='end' font-size='10' fill='var(--mute)'>{f(v)}</text>")
    if ref is not None:
        parts.append(f"<line x1='{L}' x2='{w - R}' y1='{Y(ref):.1f}' y2='{Y(ref):.1f}' stroke='var(--mute)' "
                     f"stroke-width='1' opacity='.6'/>")
    parts.append(f"<text x='{L}' y='{h - 3}' font-size='10' fill='var(--mute)'>{escape(labels[0])}</text>"
                 f"<text x='{w - R}' y='{h - 3}' font-size='10' fill='var(--mute)' text-anchor='end'>{escape(labels[-1])}</text>")
    for s in series:
        d, pen = [], False
        for i, v in enumerate(s["values"]):
            if v is None:
                pen = False
                continue
            d.append(f"{'L' if pen else 'M'}{X(i):.1f},{Y(v):.1f}")
            pen = True
        dash = " stroke-dasharray='4 3'" if s.get("dash") else ""
        parts.append(f"<path d='{' '.join(d)}' fill='none' stroke='{s['color']}' stroke-width='2' "
                     f"stroke-linejoin='round' stroke-linecap='round'{dash}/>")
    if marker is not None and series and series[0]["values"][marker] is not None:
        mv = series[0]["values"][marker]
        parts.append(f"<circle cx='{X(marker):.1f}' cy='{Y(mv):.1f}' r='4.5' fill='{series[0]['color']}' "
                     f"stroke='var(--panel)' stroke-width='2'/>")
    parts.append(f"<line class='xh' x1='0' x2='0' y1='{T}' y2='{h - B}' stroke='var(--mute)' stroke-width='1' visibility='hidden'/>")
    data = json.dumps({"labels": labels, "fmt": fmt, "L": L, "R": R, "w": w,
                       "series": [{"name": s["name"], "values": s["values"], "color": s["color"]} for s in series]})
    return (f"<div class='chart' data-chart='{escape(data)}'><svg viewBox='0 0 {w} {h}' role='img' "
            f"aria-label='{escape(', '.join(s['name'] for s in series))} chart'>{''.join(parts)}</svg>"
            f"<div class='tip'></div></div>")


CHART_JS = """<script>
document.querySelectorAll('.chart').forEach(el=>{
 const d=JSON.parse(el.dataset.chart),svg=el.querySelector('svg'),tip=el.querySelector('.tip'),xh=svg.querySelector('.xh');
 const n=d.labels.length,f=v=>v==null?'—':(d.fmt==='pct'?(v>=0?'+':'')+(v*100).toFixed(1)+'%':v.toFixed(1));
 function show(ev){const r=svg.getBoundingClientRect(),sx=d.w/r.width,x=(ev.clientX-r.left)*sx;
  let i=Math.round((x-d.L)/(d.w-d.L-d.R)*(n-1));i=Math.max(0,Math.min(n-1,i));
  const px=d.L+(d.w-d.L-d.R)*i/(n-1);xh.setAttribute('x1',px);xh.setAttribute('x2',px);xh.setAttribute('visibility','visible');
  tip.innerHTML='<b>'+d.labels[i]+'</b>'+d.series.map(s=>'<br><span style="color:'+s.color+'">●</span> '+s.name+': '+f(s.values[i])).join('');
  tip.style.display='block';const left=px/sx;tip.style.left=Math.min(Math.max(0,left-tip.offsetWidth/2),r.width-tip.offsetWidth)+'px';tip.style.top='-6px';
  tip.style.transform='translateY(-100%)';}
 svg.addEventListener('pointermove',show);svg.addEventListener('pointerdown',show);
 svg.addEventListener('pointerleave',()=>{tip.style.display='none';xh.setAttribute('visibility','hidden');});
});
</script>"""


def _head(data: dict | None) -> str:
    cfg = load_profile()
    return _header({"asof": (data or {}).get("asof", "?")}, cfg)


def _era(data: dict) -> str:
    e = data.get("era") or {}
    po, lv = e.get("price_only"), e.get("live")
    bits = []
    u = e.get("universe") or {}
    if u:
        bits.append(f"Universe: <b>{escape(u.get('label', ''))}</b>"
                    + (" — no survivorship bias, except ~2% of member-days with no price data (acquired/delisted)."
                       if u.get("mode") == "pit500" else " — survivor list, so results read optimistic."))
    if po:
        bits.append(f"Price-only history {po['start']} → {po['end']} ({po['days']} days); earnings and "
                    "insider history joined point-in-time.")
    if lv:
        bits.append(f"Live snapshots {lv['start']} → {lv['end']} ({lv['days']} days): all factors.")
    return f"<div class='notes'>{' '.join(bits)} Entries fill at the next day's open; returns are vs SPY.</div>"


def _fmt(x, f: str) -> str:
    return "—" if x is None else f.format(x)


def _expect_section() -> str:
    import json as _json
    from .config import db_path
    try:
        g = _json.loads((db_path().parent / "expect_grade.json").read_text())
    except Exception:
        return ""
    if not g.get("n"):
        return ""
    sig = "".join(f"<tr><td>{escape(s['factor'])}</td><td class='num'>{s['n']}</td>"
                  f"<td class='num'>{_fmt(s['ic_surprise'], '{:+.2f}')}</td><td class='num'>{_fmt(s['ic_reaction'], '{:+.2f}')}</td></tr>"
                  for s in g["signals"])
    bk = "".join(f"<tr><td>{escape(b['bucket'])}</td><td class='num'>{b['n']}</td><td class='num'>{b['beat_rate']:.0%}</td>"
                 f"<td class='num'>{b['avg_surprise']:+.1%}</td><td class='num'>{_fmt(b['avg_reaction'], '{:+.2%}')}</td></tr>"
                 for b in g.get("crowd_buckets", []))
    return ("<h2>Pre-earnings signals scorecard <span class='sub'>(" + str(g["n"]) + " reports graded, "
            + str(g.get("pending", 0)) + " pending — needs ~100+ before trusting)</span></h2>"
            "<div class='grid2'><div class='panel scroll'><table><thead><tr><th>Signal</th><th class='num'>n</th>"
            "<th class='num'>IC vs surprise</th><th class='num'>IC vs 2-day move</th></tr></thead><tbody>" + sig +
            "</tbody></table></div><div class='panel scroll'><table><thead><tr><th>Crowd said</th><th class='num'>n</th>"
            "<th class='num'>Beat rate</th><th class='num'>Avg surprise</th><th class='num'>2-day move vs SPY</th></tr>"
            "</thead><tbody>" + bk + "</tbody></table></div></div>")


def _robust_section(rows: list | None) -> str:
    rows = [r for r in (rows or []) if r.get("mean") is not None]
    if not rows:
        return ""
    pc = lambda x: _pct(x, digits=2)
    body = []
    for r in rows:
        bm, xb = r["busiest_month"], r["ex_busiest"]
        body.append(
            f"<tr><td>{escape(r['label'])}</td><td class='num'>{r['n']}</td>"
            f"<td class='num {_cls(r['mean'])}'>{pc(r['mean'])}</td>"
            f"<td class='num'>{_fmt(r['t_naive'], '{:+.1f}')}</td><td class='num'><b>{_fmt(r['t_weekly'], '{:+.1f}')}</b></td>"
            f"<td class='num {_cls(r['calm']['mean'])}'>{pc(r['calm']['mean'])} <span class='sub'>({r['calm']['n']})</span></td>"
            f"<td class='num {_cls(r['stress']['mean'])}'>{pc(r['stress']['mean'])} <span class='sub'>({r['stress']['n']})</span></td>"
            f"<td class='num'>{escape(bm['month'])} <span class='sub'>{bm['share']:.0%}</span></td>"
            f"<td class='num {_cls(xb['mean'])}'>{pc(xb['mean'])}</td>"
            f"<td class='num'>{escape(r['quarters_positive'])}</td></tr>")
    return ("<h2>Is the edge real? <span class='sub'>(20D vs the average stock; t per week counts each week once, "
            "since same-week events move together)</span></h2>"
            "<div class='panel scroll'><table><thead><tr><th>Setup</th><th class='num'>n</th><th class='num'>Avg</th>"
            "<th class='num'>t (events)</th><th class='num'>t (weeks)</th><th class='num'>Calm mkt</th>"
            "<th class='num'>Stress mkt</th><th class='num'>Busiest month</th><th class='num'>Without it</th>"
            f"<th class='num'>Qtrs +</th></tr></thead><tbody>{''.join(body)}</tbody></table></div>")


def _market_section(mk: dict | None) -> str:
    if not mk or not mk.get("by_state"):
        return ""
    rows = "".join(
        f"<tr><td>{escape(r['label'])}</td><td class='num'>{r['days']}</td>"
        f"<td class='num {_cls(r['spy_20d'])}'>{_pct(r['spy_20d'], digits=2)}</td>"
        f"<td class='num {_cls(r['ew_20d'])}'>{_pct(r['ew_20d'], digits=2)}</td>"
        f"<td class='num'>{_fmt(r['ew_hit'], '{:.0%}')}</td>"
        f"<td class='num'>{_fmt(r['t'], '{:+.1f}')}</td></tr>" for r in mk["by_state"])
    ftd = ", ".join(f"{escape(x['date'])} ({_pct(x['spy_20d'])} 20d)" for x in (mk.get("follow_through_days") or [])[-10:])
    cur = (mk.get("current") or {}).get("text", "")
    return ("<h2>Market direction <span class='sub'>(O'Neil's M: distribution days and follow-through days on SPY)"
            "</span></h2>"
            f"<div class='notes'>Now: <b>{escape(cur)}</b>"
            + (f"<br>Follow-through days: {ftd}" if ftd else "") + "</div>"
            "<div class='panel scroll'><table><thead><tr><th>Market state</th><th class='num'>Days</th>"
            "<th class='num'>SPY next 20D</th><th class='num'>Avg stock next 20D</th><th class='num'>Hit</th>"
            f"<th class='num'>t</th></tr></thead><tbody>{rows}</tbody></table></div>")


def _lab_section(lb: dict | None) -> str:
    if not lb:
        return ("<h2>Strategy lab</h2><div class='notes'>Run <code>python -m swingrank lab</code> to test ~70 "
                "entry/exit/market-filter combinations with walk-forward validation.</div>")
    p = lb["periods"]
    fam = []
    for title, key in (("Entry", "by_entry"), ("Exit", "by_exit"), ("Market filter", "by_regime")):
        rows = "".join(
            (f"<tr><td>{escape(v['label'])}</td><td colspan='3' class='sub'>no trades — needs event history</td></tr>"
             if v.get("no_data") else
             f"<tr><td>{escape(v['label'])}</td><td class='num {_cls(v['is_excess'])}'>{_pct(v['is_excess'])}</td>"
             f"<td class='num {_cls(v['oos_excess'])}'><b>{_pct(v['oos_excess'])}</b></td>"
             f"<td class='num'>{_pct(v['oos_dd'])}</td></tr>")
            for _, v in sorted(lb[key].items(), key=lambda kv: -(kv[1]["oos_excess"] if kv[1]["oos_excess"] is not None else -9)))
        fam.append(f"<div class='card' style='padding:0'><table><thead><tr><th>{title}</th>"
                   f"<th class='num'>Picked</th><th class='num'>Held-out</th><th class='num'>DD</th></tr></thead>"
                   f"<tbody>{rows}</tbody></table></div>")
    top = "".join(
        f"<tr><td>{'✓' if c['id'] in lb['holds_up'] else ''}</td><td>{escape(c['label'])}</td>"
        f"<td class='num {_cls((c.get('is') or {}).get('excess'))}'>{_pct((c.get('is') or {}).get('excess'))}</td>"
        f"<td class='num {_cls((c.get('oos') or {}).get('excess'))}'><b>{_pct((c.get('oos') or {}).get('excess'))}</b></td>"
        f"<td class='num'>{_pct((c.get('oos') or {}).get('max_dd'))}</td>"
        f"<td class='num'>{(c.get('oos') or {}).get('trades', 0)}</td>"
        f"<td class='num'>{_pct((c.get('oos') or {}).get('win'), signed=False, digits=0)}</td></tr>"
        for c in lb["top"])
    snippet = (f"<details style='margin-top:8px'><summary class='sub'>YAML to paper-trade the survivors</summary>"
               f"<pre>{escape(lb['yaml'])}</pre></details>") if lb.get("yaml") else ""
    return (f"<h2>Strategy lab <span class='sub'>({lb['n_combos']} combos · picked on {p['in_sample'][0]}→"
            f"{p['in_sample'][1]}, checked on unseen {p['out_of_sample'][0]}→{p['out_of_sample'][1]})</span></h2>"
            "<div class='sub' style='margin-bottom:8px'>Medians across every combo that used each choice — "
            "the held-out column is the honest one. Excess = return minus the equal-weight universe "
            "(the average stock).</div>"
            f"<div class='grid2'>{''.join(fam)}</div>"
            "<h2 style='font-size:14px'>Top 12 picked in-sample <span class='sub'>(✓ = still beat the average stock on the unseen "
            "stretch)</span></h2><div class='panel scroll'><table><thead><tr><th></th><th>Rule</th>"
            "<th class='num'>Picked</th><th class='num'>Held-out</th><th class='num'>DD</th><th class='num'>Trades</th>"
            f"<th class='num'>Win</th></tr></thead><tbody>{top}</tbody></table></div>{snippet}")


# -------------------------------------------------------------- tracker

@app.get("/tracker", response_class=HTMLResponse)
def tracker():
    data = research.load()
    if not data:
        return _page("Tracker · SwingRank", _head(None) + NO_DATA)
    mv = "".join(
        f"<tr><td class='num'>{m['rank'] or ''}</td><td>"
        + (f"<a href='t/{escape(m['ticker'])}'><span class='tk'>{escape(m['ticker'])}</span></a>" if m["rank"]
           else f"<span class='tk'>{escape(m['ticker'])}</span>")
        + f"</td><td>{''.join(f'<span class=bd>{b}</span>' for b in (m['badges'] or ''))}</td>"
          f"<td class='num hm'>{_num(m['close'])}</td><td class='num {_cls(m['d1'])}'>{_pct(m['d1'])}</td>"
          f"<td class='num {_cls(m['d5'])}'>{_pct(m['d5'])}</td></tr>"
        for m in data.get("movers", []))
    cards = []
    for s in data.get("strategies", []):
        a, st = s.get("actions") or {}, s.get("stats") or {}
        buys = ", ".join(a.get("buy") or []) or "—"
        sells = ", ".join(f"{x['ticker']} ({x['reason']})" for x in a.get("sell") or []) or "—"
        op = s.get("open") or []
        rows = "".join(f"<tr><td>{escape(p['ticker'])}</td><td class='num'>{p['days']}d</td>"
                       f"<td class='num {_cls(p['ret'])}'>{_pct(p['ret'])}</td>"
                       f"<td class='num'>{_num(p.get('stop') or p.get('trail'))}</td></tr>" for p in op)
        cards.append(
            f"<div class='card'><h3>{escape(s['label'])}</h3>"
            f"<div class='sub'>Buy at open: <b>{escape(buys)}</b></div>"
            f"<div class='sub'>Sell at open: <b>{escape(sells)}</b></div>"
            f"<div class='sub'>{len(op)} open · since {escape(str(st.get('start', '—')))}: "
            f"<span class='{_cls(st.get('total_return'))}'>{_pct(st.get('total_return'))}</span> vs SPY "
            f"{_pct(st.get('spy_return'))}</div>"
            + (f"<details><summary class='sub'>open positions</summary><table><thead><tr><th>Ticker</th>"
               f"<th class='num'>Held</th><th class='num'>P&amp;L</th><th class='num'>Stop</th></tr></thead>"
               f"<tbody>{rows}</tbody></table></details>" if op else "")
            + "</div>")
    coh = "".join(
        f"<tr><td>{escape(c['asof'])}</td><td class='hm sub'>{escape(', '.join(c['tickers'][:5]))}"
        f"{'…' if len(c['tickers']) > 5 else ''}</td>"
        + "".join(f"<td class='num {_cls(c.get(f'x{h}'))}'>{_pct(c.get(f'x{h}'))}</td>" for h in (1, 5, 10, 20))
        + f"<td class='num hm'>{_pct(c.get('hit5'), signed=False, digits=0)}</td></tr>"
        for c in data.get("cohorts", [])[:40])
    body = (_head(data) + _era(data) +
            "<h2>Today's top 25 <span class='sub'>(price move on the ranking day)</span></h2>"
            "<div class='panel'><table><thead><tr><th class='num'>#</th><th>Ticker</th><th>Signals</th>"
            "<th class='num hm'>Close</th><th class='num'>1D</th><th class='num'>5D</th></tr></thead>"
            f"<tbody>{mv}</tbody></table></div>"
            "<h2>Paper portfolios <span class='sub'>(orders for the next open)</span></h2>"
            f"<div class='grid2'>{''.join(cards)}</div>"
            "<h2>Daily top-10 cohorts <span class='sub'>(average excess return vs SPY after the pick)</span></h2>"
            "<div class='panel'><table><thead><tr><th>Day</th><th class='hm'>Picks</th><th class='num'>1D</th>"
            "<th class='num'>5D</th><th class='num'>10D</th><th class='num'>20D</th><th class='num hm'>Beat SPY 5D</th>"
            f"</tr></thead><tbody>{coh or '<tr><td colspan=7 class=sub>Builds up from the first live snapshot.</td></tr>'}"
            "</tbody></table></div>" + CHART_JS)
    return _page("Tracker · SwingRank", body)


# ------------------------------------------------------------- research

@app.get("/research", response_class=HTMLResponse)
def research_page():
    data = research.load()
    if not data:
        return _page("Research · SwingRank", _head(None) + NO_DATA)

    # strategies
    srows, charts = [], []
    strategies = sorted(data.get("strategies", []), key=lambda s: -((s.get("stats") or {}).get("total_return") or -9))
    for s in strategies:
        st = s.get("stats") or {}
        tr, sp, ew = st.get("total_return"), st.get("spy_return"), st.get("ew_return")
        if not st.get("trades"):
            srows.append(f"<tr><td><b style='font-weight:600'>{escape(s['label'])}</b></td>"
                         "<td colspan='10' class='sub'>No trades yet — its signals need live data "
                         "(insider / X / congress / revisions), which builds up nightly.</td></tr>")
            continue
        srows.append(
            f"<tr><td><b style='font-weight:600'>{escape(s['label'])}</b></td>"
            f"<td class='num {_cls(tr)}'>{_pct(tr)}</td>"
            f"<td class='num {_cls(None if tr is None or sp is None else tr - sp)}'>"
            f"{_pct(None if tr is None or sp is None else tr - sp)}</td>"
            f"<td class='num {_cls(None if tr is None or ew is None else tr - ew)}'>"
            f"{_pct(None if tr is None or ew is None else tr - ew)}</td>"
            f"<td class='num'>{_pct(st.get('max_drawdown'))}</td><td class='num'>{st.get('trades', 0)}</td>"
            f"<td class='num'>{_pct(st.get('win_rate'), signed=False, digits=0)}</td>"
            f"<td class='num'>{_pct(st.get('avg_win'))} / {_pct(st.get('avg_loss'))}</td>"
            f"<td class='num'>{_num(st.get('profit_factor'))}</td><td class='num'>{_num(st.get('avg_days'), '{:.0f}')}</td>"
            f"<td class='num {_cls(st.get('live_return'))}'>{_pct(st.get('live_return'))}</td></tr>")
        c = s.get("curve") or {}
        charts.append(f"<div class='card'><h3>{escape(s['label'])}</h3>" + line_chart(
            [{"name": "Strategy", "values": c.get("strategy", []), "color": "var(--s1)"},
             *([{"name": "Avg stock", "values": c["ew"], "color": "var(--s2)"}] if c.get("ew") else []),
             {"name": "SPY", "values": c.get("spy", []), "color": "var(--ref)", "dash": True}],
            c.get("dates", []), fmt="idx", ref=100) + "</div>")

    # timing / event studies
    erows, echarts = [], []
    for e in data.get("events", []):
        if not e.get("n"):
            continue
        erows.append(
            f"<tr><td>{escape(e['label'])}</td><td class='num'>{e['n']}</td>"
            f"<td class='num'>{_peak(e)}</td><td class='num {_cls(e.get('peak_excess'))}'>{_pct(e.get('peak_excess'))}</td>"
            + "".join(f"<td class='num {_cls(e.get(f'd{h}'))}'>{_pct(e.get(f'd{h}'))}"
                      + (f"<span class='sub'> t {e[f't{h}']:.1f}</span>" if e.get(f't{h}') is not None else "")
                      + "</td>" for h in (5, 10, 20))
            + f"<td class='num'>{_pct(e.get('hit20'), signed=False, digits=0)}</td>"
              f"<td class='num'>{_pct(e.get('mae_median'))}</td>"
              f"<td class='num'>{_pct(-e['suggested_stop']) if e.get('suggested_stop') else '—'}</td></tr>")
        if e.get("mean_path"):
            pk = e.get("peak_day")
            echarts.append(f"<div class='card'><h3>{escape(e['label'])}</h3>"
                           f"<div class='sub'>n={e['n']} · peak day {_peak(e)} ({_pct(e.get('peak_excess'))})</div>"
                           + line_chart([{"name": "Avg excess vs SPY", "values": e["mean_path"], "color": "var(--s1)"}],
                                        [f"day {k + 1}" for k in range(len(e["mean_path"]))], ref=0,
                                        marker=(pk - 1) if pk else None) + "</div>")

    # factors
    ics = sorted(data.get("ic", []), key=lambda r: (r["kind"] != "score", r["kind"] != "pillar",
                                                      -((r.get("h20") or {}).get("ic") or -9)))
    sugg = data.get("suggestions") or {}
    sf = {f: v for p in (sugg.get("factors") or {}).values() for f, v in p.items()}
    sp = sugg.get("pillars") or {}
    frows = []
    waiting = [r["name"][7:] for r in ics if r["kind"] == "pillar" and not (r.get("h20") or {}).get("n_days")]
    for r in ics:
        if r["kind"] == "pillar" and r["name"][7:] in waiting:
            continue
        def cell(h):
            s = r.get(f"h{h}") or {}
            if not s.get("n_days"):
                return "<td class='num sub'>—</td>"
            t = s.get("t")
            strong = t is not None and abs(t) >= 2
            return (f"<td class='num {_cls(s['ic']) if strong else ''}'>{s['ic']:+.3f}"
                    f"<span class='sub'> {('t ' + format(t, '.1f')) if t is not None else ''}</span></td>")
        s20 = r.get("h20") or {}
        name = r["name"]
        if r["kind"] == "pillar":
            sg = (sp.get(name[7:]) or {}).get("suggested")
        elif r["kind"] == "factor":
            sg = (sf.get(name) or {}).get("suggested")
        else:
            sg = None
        cur = r.get("weight")
        frows.append(
            f"<tr><td><b style='font-weight:{700 if r['kind'] != 'factor' else 500}'>{escape(name)}</b>"
            f"<span class='nm'>{escape(r.get('pillar') or r['kind'])} · {s20.get('n_days', 0)} days</span></td>"
            + cell(5) + cell(10) + cell(20)
            + f"<td class='num'>{_pct(s20.get('hit'), signed=False, digits=0)}</td>"
              f"<td class='num {_cls(s20.get('spread'))}'>{_pct(s20.get('spread'))}</td>"
              f"<td class='num'>{'' if cur is None else format(cur, 'g')}</td>"
              f"<td class='num'>{'—' if sg is None else format(sg, 'g')}</td></tr>")
    flags = "".join(f"<li>{escape(x)}</li>" for x in sugg.get("flags", []))
    lab_html = _lab_section(lab.load())
    body = (_head(data) + _era(data) + lab_html + _expect_section() + _robust_section(data.get("robustness"))
            + _market_section(data.get("market")) +
            "<h2>Paper portfolios <span class='sub'>(sorted by total return)</span></h2>"
            "<div class='panel scroll'><table><thead><tr><th>Rule set</th><th class='num'>Return</th>"
            "<th class='num'>vs SPY</th><th class='num'>vs avg stock</th><th class='num'>Max DD</th><th class='num'>Trades</th><th class='num'>Win</th>"
            "<th class='num'>Avg win / loss</th><th class='num'>PF</th><th class='num'>Days</th>"
            f"<th class='num'>Live</th></tr></thead><tbody>{''.join(srows)}</tbody></table></div>"
            "<div class='legend'><span><i style='border-color:var(--s1)'></i>Strategy</span>"
            "<span><i style='border-color:var(--s2)'></i>Avg stock (equal-weight)</span>"
            "<span><i style='border-color:var(--ref);border-top-style:dashed'></i>SPY</span>"
            "<span>both indexed to 100</span></div>"
            f"<div class='grid2'>{''.join(charts)}</div>"
            "<h2>Timing <span class='sub'>(average path vs the average stock after each signal first appears; "
            "dot = best exit day)</span></h2>"
            "<div class='panel scroll'><table><thead><tr><th>Signal</th><th class='num'>n</th><th class='num'>Peak day</th>"
            "<th class='num'>Peak</th><th class='num'>5D</th><th class='num'>10D</th><th class='num'>20D</th>"
            "<th class='num'>Win 20D</th><th class='num'>Typical dip</th><th class='num'>Stop*</th></tr></thead>"
            f"<tbody>{''.join(erows)}</tbody></table></div>"
            "<div class='sub' style='margin:6px 0 8px'>*Stop that 80% of eventual winners never hit "
            "(from their lowest low in the first 20 days).</div>"
            f"<div class='grid2'>{''.join(echarts)}</div>"
            f"<h2>What predicts returns <span class='sub'>(rank correlation with forward excess return; "
            f"|t| ≥ 2 is colored; suggestions use {sugg.get('horizon', 20)}D)</span></h2>"
            + (f"<div class='notes'><ul style='margin:0;padding-left:18px'>{flags}</ul></div>" if flags else "")
            + (f"<div class='sub' style='margin-bottom:6px'>Waiting for live history: "
               f"{escape(', '.join(waiting))} pillars.</div>" if waiting else "")
            + "<div class='panel scroll'><table><thead><tr><th>Factor / pillar</th><th class='num'>IC 5D</th>"
            "<th class='num'>IC 10D</th><th class='num'>IC 20D</th><th class='num'>Hit</th><th class='num'>Top–bottom 20D</th>"
            f"<th class='num'>Weight</th><th class='num'>Suggested</th></tr></thead><tbody>{''.join(frows)}</tbody>"
            "</table></div><div class='sub' style='margin-top:6px'>Suggestions are proportional to each factor's "
            "risk-adjusted IC within its pillar; blank = not enough history yet. Nothing changes until you edit "
            "weights/swing.yaml.</div>" + CHART_JS)
    return _page("Research · SwingRank", body)
