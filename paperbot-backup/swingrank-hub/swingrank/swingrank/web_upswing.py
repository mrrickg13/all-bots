"""Upswing tab: did a high score come BEFORE a run-up? (see upswing.py)

  /upswing                 live grade by score decile + pillar, momentum history test, run dates
  /upswing?view=shown      the same, graded on the rankings saved each night (as the dashboard showed them)
  /upswing/d/{date}        one run, stock by stock: UP / STOP / none / open
Reads data/upswing_live*.json and data/upswing_history.json (refreshed nightly / by the CLI).
"""
from __future__ import annotations

import json
import math
from html import escape

import pandas as pd
from fastapi.responses import HTMLResponse

from . import storage, upswing
from .config import db_path
from .web import _page, _tabs, app


def _read(name: str) -> dict | None:
    try:
        return json.loads((db_path().parent / name).read_text())
    except Exception:
        return None


def _p(v, signed=False) -> str:
    if v is None or (isinstance(v, float) and math.isnan(v)):
        return "—"
    return f"{v:+.1%}" if signed else f"{v:.0%}"


def _t(v) -> str:
    return "—" if v is None else f"{v:+.1f}"


def _money(v) -> str:
    return "—" if v is None or pd.isna(v) else f"${v:,.2f}"


def _header(root: str, sub: str = "") -> str:
    return (_tabs("upswing", root) +
            f"<header><div><h1><a href='{root}upswing'>Swing<b>Rank</b> Upswing</a></h1>"
            f"<div class='sub'>{sub}</div></div></header>")


def _bar(up, stop) -> str:
    """Two-tone bar: share that went up first (green) and share stopped first (orange)."""
    u = 0 if up is None else max(0.0, min(1.0, up))
    s = 0 if stop is None else max(0.0, min(1.0 - u, stop))
    return (f"<div style='display:flex;height:10px;border-radius:5px;overflow:hidden;background:var(--chip);min-width:120px'>"
            f"<i style='width:{u * 100:.1f}%;background:var(--pos)'></i>"
            f"<i style='width:{s * 100:.1f}%;background:var(--neg);opacity:.75'></i></div>")


def _verdict_color(v: str) -> str:
    return {"HOLDS UP": "var(--pos)", "hurts": "var(--neg)"}.get(v, "var(--mute)")


@app.get("/upswing", response_class=HTMLResponse)
def upswing_index(view: str = "rescored"):
    shown = view == "shown"
    live = _read("upswing_live_as_shown.json" if shown else "upswing_live.json")
    hist = _read("upswing_history.json")
    p = (live or hist or {}).get("upswing") or upswing.DEFAULT
    bold = " style='font-weight:700;text-decoration:underline'"
    toggle = (f"<a href='upswing'{'' if shown else bold}>Today's weights</a> · "
              f"<a href='upswing?view=shown'{bold if shown else ''}>As shown each night</a>")
    body = _header("", f"upswing = buy next open, +{p['gain']:.0%} before -{p['stop']:.0%} within {p['days']} trading days"
                   f" · {toggle}")
    if not live:
        cmd = "upswing live --as-shown" if shown else "upswing live"
        body += (f"<div class='notes'>No live grade yet. It refreshes every night; to build it now run "
                 f"<code>.venv/bin/python -m swingrank {cmd}</code>.</div>")
    else:
        b = live["buckets"]
        top, bot = b[0], b[-1]
        body += (
            "<div class='notes'>" + ("Graded on the rankings saved each night, with that night's weights." if shown else
            "Every past run re-scored with <b>today's</b> weights: does the current setup work?") +
            " 'So far' counts runs whose 20-day window is still open; it's fair between deciles because they share "
            "the same dates." + (" <b>Few days of data: read as a direction, not proof.</b>" if live["calendar_days"] < 60 else "")
            + "</div><div class='kpis'>"
            f"<div class='kpi'><div>Runs graded</div><b>{live['runs']}</b><span class='sub'> {escape(live['first'])} → {escape(live['last'])}</span></div>"
            f"<div class='kpi'><div>Top 10% up first</div><b style='color:var(--pos)'>{_p(top['up_so_far'])}</b>"
            f"<span class='sub'> stopped {_p(top['stopped_so_far'])}</span></div>"
            f"<div class='kpi'><div>All stocks up first</div><b>{_p(live['base_up_so_far'])}</b>"
            f"<span class='sub'> matured hit {_p(live['base_hit_matured'])}</span></div>"
            f"<div class='kpi'><div>Bottom 10% up first</div><b>{_p(bot['up_so_far'])}</b>"
            f"<span class='sub'> stopped {_p(bot['stopped_so_far'])}</span></div></div>")
        rows = "".join(
            f"<tr><td class='num'>{r['bucket']}</td><td class='num hm'>{r['n']}</td>"
            f"<td>{_bar(r['up_so_far'], r['stopped_so_far'])}</td>"
            f"<td class='num'>{_p(r['up_so_far'])}</td><td class='num'>{_p(r['stopped_so_far'])}</td>"
            f"<td class='num hm'>{_p(r['ret_so_far'], True)}</td><td class='num hm'>{r['matured']}</td>"
            f"<td class='num'>{_p(r['hit'])}</td><td class='num hm'>{_p(r['ret'], True)}</td></tr>" for r in b)
        body += ("<h2>By score decile <span class='sub'>(1 = top 10%; green = up first, orange = stopped first)</span></h2>"
                 "<div class='panel'><table><thead><tr><th class='num'>Decile</th><th class='num hm'>Rows</th><th></th>"
                 "<th class='num'>Up so far</th><th class='num'>Stopped</th><th class='num hm'>Return so far</th>"
                 "<th class='num hm'>Matured</th><th class='num'>Hit</th><th class='num hm'>20d return</th></tr></thead>"
                 f"<tbody>{rows}</tbody></table></div>")
        ok = lambda v: isinstance(v, (int, float)) and not math.isnan(v)
        pil = [r for r in live.get("pillars", []) if ok(r.get("top_so_far")) and ok(r.get("bottom_so_far"))]
        if pil:
            pil.sort(key=lambda r: -((r["top_so_far"] or 0) - (r["bottom_so_far"] or 0)))
            prow = "".join(
                f"<tr><td>{escape(r['name'].replace('pillar_', ''))}</td><td class='num'>{_p(r['top_so_far'])}</td>"
                f"<td class='num'>{_p(r['bottom_so_far'])}</td>"
                f"<td class='num' style='color:{'var(--pos)' if r['top_so_far'] > r['bottom_so_far'] else 'var(--neg)'}'>"
                f"{(r['top_so_far'] - r['bottom_so_far']) * 100:+.0f} pts</td></tr>" for r in pil)
            body += ("<h2>By pillar <span class='sub'>(up first so far: top 20% of the pillar vs bottom 20%)</span></h2>"
                     "<div class='panel'><table><thead><tr><th>Pillar</th><th class='num'>Top 20%</th>"
                     f"<th class='num'>Bottom 20%</th><th class='num'>Gap</th></tr></thead><tbody>{prow}</tbody></table></div>")
    # run dates
    try:
        con = storage.connect(db_path())
        runs = upswing.saved_dates(con) if shown else upswing.full_runs(con)
        con.close()
    except Exception:
        runs = []
    if runs:
        q = "?view=shown" if shown else ""
        chip = ("display:inline-block;padding:5px 10px;border:1px solid var(--line);border-radius:999px;"
                "background:var(--panel);font-size:13px")
        links = " ".join(f"<a style='{chip}' href='upswing/d/{escape(d)}{q}'>{escape(d)}</a>" for d in reversed(runs))
        body += (f"<h2>Runs <span class='sub'>(open one to see which stocks swung up)</span></h2>"
                 f"<div style='display:flex;flex-wrap:wrap;gap:6px'>{links}</div>")
    if hist:
        hrows = "".join(
            f"<tr><td>{escape(r['name'])}</td><td class='num hm'>{_p(r['train']['top'])}</td>"
            f"<td class='num hm'>{_p(r['train']['base'])}</td><td class='num'>{_p(r['test']['top'])}</td>"
            f"<td class='num'>{_p(r['test']['base'])}</td><td class='num'>{(r['test']['lift'] or 0):.2f}</td>"
            f"<td class='num hm'>{_t(r['test']['t'])}</td>"
            f"<td style='color:{_verdict_color(upswing.verdict(r))};font-weight:600'>{escape(upswing.verdict(r))}</td></tr>"
            for r in sorted(hist["rows"], key=lambda r: -(r["test"]["lift"] or 0)))
        body += (f"<h2>Momentum history test <span class='sub'>({escape(hist['universe'])}; {hist['first']} → {hist['last']}, "
                 f"held out from {hist['holdout_from']}; run <code>upswing history</code> to refresh)</span></h2>"
                 "<div class='panel'><table><thead><tr><th>Design</th><th class='num hm'>Train top 20%</th>"
                 "<th class='num hm'>Base</th><th class='num'>Held-out top 20%</th><th class='num'>Base</th>"
                 "<th class='num'>Lift</th><th class='num hm'>t</th><th>Verdict</th></tr></thead>"
                 f"<tbody>{hrows}</tbody></table></div>")
    return _page("Upswing · SwingRank", body)


@app.get("/upswing/d/{asof}", response_class=HTMLResponse)
def upswing_date(asof: str, view: str = "rescored", top: int = 50):
    shown = view == "shown"
    try:
        rep = upswing.date_report(asof, top=max(5, min(top, 500)), as_shown=shown)
    except SystemExit as e:
        return _page("Upswing · SwingRank", _header("../../") + f"<div class='notes'>{escape(str(e))}</div>")
    p = rep["upswing"]
    colors = {"UP": "var(--pos)", "STOP": "var(--neg)"}
    rows = []
    for tk, r in rep["picks"].iterrows():
        st = str(r.get("status"))
        d = r.get("day")
        res = st + (f" day {int(d)}" if pd.notna(d) else "")
        rows.append(
            f"<tr><td class='num'>{int(r['rank'])}</td><td><a href='../../t/{escape(tk)}'><span class='tk'>{escape(tk)}</span></a></td>"
            f"<td class='num hm'>{r['total']:.1f}</td>"
            f"<td class='num hm'>{_money(r.get('entry'))}</td>"
            f"<td style='color:{colors.get(st, 'var(--mute)')};font-weight:600'>{escape(res)}</td>"
            f"<td class='num'>{_p(r.get('best'), True)}</td><td class='num'>{_p(r.get('ret_now'), True)}</td></tr>")
    def mix(m):
        n = m["n"] or 1
        return m["UP"] / n, m["STOP"] / n
    tu, ts_ = mix(rep["mix_top"])
    au, as_ = mix(rep["mix_all"])
    bu, bs = mix(rep["mix_bottom"])
    helped = tu > au
    q = "?view=shown" if shown else ""
    body = (_header("../../", f"run {escape(rep['asof'])} · {escape(rep['source'])} · "
                    f"{rep['days_in']} of {p['days']} days passed · <a href='../../upswing{q}'>all runs</a>") +
            f"<div class='notes'>Buy at the next open; <b style='color:var(--pos)'>UP</b> = +{p['gain']:.0%} came before "
            f"-{p['stop']:.0%}; <b style='color:var(--neg)'>STOP</b> = -{p['stop']:.0%} came first; none = neither in "
            f"{p['days']} days; open = still inside the window. Best = highest point reached in the window.</div>"
            "<div class='kpis'>"
            f"<div class='kpi'><div>Top {rep['top']} up first</div><b style='color:var(--pos)'>{_p(tu)}</b>"
            f"<span class='sub'> stopped {_p(ts_)} · avg {_p(rep['ret_top'], True)}</span></div>"
            f"<div class='kpi'><div>All ranked up first</div><b>{_p(au)}</b>"
            f"<span class='sub'> stopped {_p(as_)} · avg {_p(rep['ret_all'], True)}</span></div>"
            f"<div class='kpi'><div>Bottom {rep['top']} up first</div><b>{_p(bu)}</b><span class='sub'> stopped {_p(bs)}</span></div>"
            f"<div class='kpi'><div>SPY</div><b>{_p(rep['spy'], True)}</b></div></div>"
            f"<div class='notes' style='color:{'var(--pos)' if helped else 'var(--neg)'}'><b>The ranking "
            f"{'helped' if helped else 'did not help'} on this date</b>: {_p(tu)} of the top {rep['top']} went up first vs "
            f"{_p(au)} of all ranked stocks.</div>"
            "<div class='panel'><table><thead><tr><th class='num'>#</th><th>Ticker</th><th class='num hm'>Score</th>"
            "<th class='num hm'>Entry</th><th>Result</th><th class='num'>Best</th><th class='num'>Now</th></tr></thead>"
            f"<tbody>{''.join(rows)}</tbody></table></div>"
            f"<div class='sub' style='margin-top:8px'>Show <a href='?top=25{'&view=shown' if shown else ''}'>25</a> · "
            f"<a href='?top=50{'&view=shown' if shown else ''}'>50</a> · <a href='?top=100{'&view=shown' if shown else ''}'>100</a></div>")
    return _page(f"Upswing {rep['asof']} · SwingRank", body)
