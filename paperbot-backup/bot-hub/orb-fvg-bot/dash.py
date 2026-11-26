#!/usr/bin/env python3
"""Tiny dashboard for the ORB+FVG paper bot (stdlib only).
Serves on 127.0.0.1:$ORB_DASH_PORT (default 8094). All URLs are relative so it
works behind the bot-hub proxy at /b/<id>/."""
from __future__ import annotations

import json
import os
import sqlite3
from collections import deque
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlparse, parse_qs

ROOT = Path(__file__).resolve().parent
DATA = ROOT / os.environ.get("ORB_DATA_DIR", "data")
PORT = int(os.environ.get("ORB_DASH_PORT", "8094"))
TITLE = os.environ.get("ORB_DASH_TITLE", "ORB + FVG")
STALE_MIN = int(os.environ.get("ORB_DASH_STALE_MIN", "5"))


def status() -> dict:
    p = DATA / "status.json"
    return json.loads(p.read_text()) if p.exists() else {}


def trades(limit: int = 500) -> list[dict]:
    db = DATA / "trades.db"
    if not db.exists():
        return []
    con = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    con.row_factory = sqlite3.Row
    try:
        rows = con.execute("SELECT * FROM trades WHERE mode='paper' ORDER BY id DESC LIMIT ?", [limit]).fetchall()
    finally:
        con.close()
    return [dict(r) for r in rows]


def events(n: int = 60) -> list[dict]:
    p = DATA / "events.jsonl"
    if not p.exists():
        return []
    with p.open() as f:
        tail = deque(f, maxlen=n)
    out = []
    for line in reversed(tail):
        try:
            out.append(json.loads(line))
        except ValueError:
            pass
    return out


PAGE = r"""<!doctype html><html><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>__TITLE__</title>
<style>
:root{--bg:#0f1115;--card:#171a21;--line:#262a33;--tx:#e6e8eb;--mut:#8b919c;--up:#2fbf71;--dn:#e5484d;--acc:#4c8dff}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--tx);font:14px/1.4 system-ui,-apple-system,Segoe UI,Roboto,sans-serif;padding:12px}
h1{font-size:16px;margin:0 0 10px;display:flex;gap:8px;align-items:center;flex-wrap:wrap}
.mut{color:var(--mut);font-weight:400;font-size:12px}
.grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(110px,1fr));gap:8px;margin-bottom:10px}
.card{background:var(--card);border:1px solid var(--line);border-radius:8px;padding:8px 10px}
.k{color:var(--mut);font-size:11px;text-transform:uppercase;letter-spacing:.04em}.v{font-size:18px;font-weight:600;margin-top:2px}
.up{color:var(--up)}.dn{color:var(--dn)}
.row{display:grid;grid-template-columns:1fr;gap:10px}@media(min-width:900px){.row{grid-template-columns:2fr 1fr}}
table{width:100%;border-collapse:collapse;font-size:12px}th,td{padding:5px 6px;border-bottom:1px solid var(--line);text-align:right;white-space:nowrap}
th:first-child,td:first-child{text-align:left}th{color:var(--mut);font-weight:500;position:sticky;top:0;background:var(--card)}
.scroll{max-height:360px;overflow:auto}.pill{padding:2px 8px;border-radius:99px;font-size:12px;background:var(--line)}
.ev{font:12px ui-monospace,Menlo,monospace;padding:3px 0;border-bottom:1px solid var(--line);color:var(--mut)}.ev b{color:var(--tx);font-weight:600}
svg{width:100%;height:140px;display:block}
</style></head><body>
<h1>__TITLE__ <span class="pill" id="sym"></span><span class="pill" id="state"></span><span class="mut" id="upd"></span></h1>
<div class="grid" id="today"></div>
<div class="grid" id="stats"></div>
<div class="card" style="margin-bottom:10px"><div class="k">Equity (paper, $)</div><svg id="eq" preserveAspectRatio="none"></svg></div>
<div class="row">
 <div class="card"><div class="k" style="margin-bottom:6px">Trades</div><div class="scroll"><table id="tt"></table></div></div>
 <div class="card"><div class="k" style="margin-bottom:6px">Events</div><div class="scroll" id="ev"></div></div>
</div>
<script>
const $=id=>document.getElementById(id);
const money=v=>v==null?'–':(v<0?'-$':'$')+Math.abs(v).toLocaleString(undefined,{maximumFractionDigits:2});
const cls=v=>v>0?'up':v<0?'dn':'';
const card=(k,v,c='')=>`<div class="card"><div class="k">${k}</div><div class="v ${c}">${v}</div></div>`;
const t=s=>s?new Date(s).toLocaleTimeString([], {hour:'2-digit',minute:'2-digit',timeZone:'America/New_York'}):'';
async function j(u){const r=await fetch(u,{cache:'no-store'});return r.json()}
function equity(tr){
  const svg=$('eq'),pts=[0];tr.slice().reverse().forEach(x=>pts.push(pts[pts.length-1]+x.pnl_usd));
  if(pts.length<2){svg.innerHTML='<text x="8" y="70" fill="#8b919c" font-size="12">No trades yet</text>';return}
  const W=600,H=140,mn=Math.min(...pts),mx=Math.max(...pts),sp=(mx-mn)||1;
  const xy=pts.map((v,i)=>[i*W/(pts.length-1),H-6-(v-mn)/sp*(H-12)]);
  const z=H-6-(0-mn)/sp*(H-12),col=pts[pts.length-1]>=0?'#2fbf71':'#e5484d';
  svg.setAttribute('viewBox',`0 0 ${W} ${H}`);
  svg.innerHTML=`<line x1="0" x2="${W}" y1="${z}" y2="${z}" stroke="#262a33"/><polyline fill="none" stroke="${col}" stroke-width="2" vector-effect="non-scaling-stroke" points="${xy.map(p=>p.join(',')).join(' ')}"/>`;
}
async function load(){
  try{
    const [s,tr,ev]=await Promise.all([j('api/status'),j('api/trades'),j('api/events')]);
    $('sym').textContent=s.symbol||'—';
    const fresh=s.updated&&(Date.now()-new Date(s.updated))<__STALE__*60e3;
    $('state').textContent=s.position?(s.position.side>0?'LONG':'SHORT'):s.breakout?(s.breakout>0?'breakout ↑':'breakout ↓'):'flat';
    $('upd').textContent=s.updated?(fresh?'updated ':'STALE · last ')+t(s.updated)+' ET':'no status yet';
    $('upd').className=fresh?'mut':'dn';
    const p=s.position, w=(s.or_high!=null)?(s.or_high-s.or_low).toFixed(2):'–';
    $('today').innerHTML=(s.or_high!=null?card('OR high',s.or_high)+card('OR low',s.or_low)+card('OR width',w):'')+
      (s.last_session?card('Last session',s.last_session)+card('Sessions',s.sessions):'')+
      card('Trades today',s.trades_today??0)+card('Day R',(s.day_r??0).toFixed(2),cls(s.day_r))+
      (p?card('Position',`${p.side>0?'L':'S'} ${p.contracts} @ ${p.entry}`)+card('Stop / Tgt',`${p.stop} / ${p.target}`):'');
    const a=s.all_time||{};
    $('stats').innerHTML=card('Trades',a.trades||0)+card('Net P&L',money(a.net_pnl),cls(a.net_pnl))+card('Win rate',a.trades?a.win_rate+'%':'–')+
      card('Profit factor',a.profit_factor??'–')+card('Avg R',a.avg_r??'–',cls(a.avg_r))+card('Max DD',money(a.max_drawdown))+card('Avg hold',a.avg_hold_sec!=null?a.avg_hold_sec+'s':'–');
    $('tt').innerHTML='<tr><th>Date</th><th>Side</th><th>In</th><th>Entry</th><th>Exit</th><th>Risk</th><th>R tgt</th><th>Exit why</th><th>R</th><th>P&L</th></tr>'+
      (tr.length?tr.map(x=>`<tr><td>${x.date}</td><td class="${x.side=='long'?'up':'dn'}">${x.side}</td><td>${t(x.entry_time)}</td><td>${x.entry}</td><td>${x.exit}</td><td>${x.risk_pts}</td><td>${x.r_target}R</td><td>${x.reason}</td><td class="${cls(x.r_multiple)}">${(+x.r_multiple).toFixed(2)}</td><td class="${cls(x.pnl_usd)}">${money(x.pnl_usd)}</td></tr>`).join(''):'<tr><td colspan="10" class="mut">No paper trades yet</td></tr>');
    const fmt=v=>typeof v==='number'?+v.toFixed(2):Array.isArray(v)?v.map(fmt).join('–'):v;
    const when=e=>{const x=e.ts||e.entry_time||e.at;const d=new Date(String(x).replace(' ','T'));
      return isNaN(d)?'':d.toLocaleString([], {month:'numeric',day:'numeric',hour:'2-digit',minute:'2-digit',timeZone:'America/New_York'})};
    $('ev').innerHTML=ev.filter(e=>e.kind!=='pd_array').map(e=>{const {at,kind,...r}=e;
      const d=kind==='exit'?`${r.side} ${r.reason} ${(+r.r_multiple).toFixed(2)}R ${money(r.pnl_usd)}`:Object.entries(r).filter(([k])=>!['date','ts'].includes(k)).map(([k,v])=>`${k}=${fmt(v)}`).join(' ');
      return `<div class="ev">${when(e)} <b>${kind}</b> ${d}</div>`}).join('')||'<div class="mut">No events yet</div>';
    equity(tr);
  }catch(e){$('upd').textContent='dashboard error: '+e;$('upd').className='dn'}
}
load();setInterval(load,15000);
</script></body></html>"""


class H(BaseHTTPRequestHandler):
    def _send(self, code: int, body: bytes, ctype: str) -> None:
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        u = urlparse(self.path)
        try:
            if u.path.endswith("/api/status"):
                data = status()
            elif u.path.endswith("/api/trades"):
                data = trades()
            elif u.path.endswith("/api/events"):
                n = int(parse_qs(u.query).get("n", ["60"])[0])
                data = events(min(n, 500))
            elif u.path.endswith("/healthz"):
                data = {"ok": True}
            elif u.path.endswith("favicon.ico"):
                return self._send(404, b"", "text/plain")
            else:  # any other path (incl. proxied /b/<id>/) -> the page
                return self._send(200, PAGE.replace("__TITLE__", TITLE).replace("__STALE__", str(STALE_MIN)).encode(), "text/html; charset=utf-8")
            self._send(200, json.dumps(data, default=str).encode(), "application/json")
        except Exception as e:  # keep serving even if a file is mid-write
            self._send(500, json.dumps({"error": str(e)}).encode(), "application/json")

    def log_message(self, *a):
        pass


if __name__ == "__main__":
    print(f"ORB dash on http://127.0.0.1:{PORT}/ (data: {DATA})", flush=True)
    ThreadingHTTPServer(("127.0.0.1", PORT), H).serve_forever()
