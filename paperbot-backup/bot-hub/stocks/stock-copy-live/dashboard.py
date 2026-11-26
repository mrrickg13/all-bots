"""Tiny read-only dashboard: GET / (page) and GET /api/state (JSON)."""
import json
import os
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import config
import prices
from db import DB


def live_state(db: DB):
    if config.BROKER != "webull":
        return {"broker": "paper"}
    lb = (db.get("last_block") or "").split("|", 2)
    return {
        "broker": "webull", "mode": "LIVE" if config.LIVE else "DRY-RUN", "env": config.WEBULL_ENV,
        "kill": os.path.exists(config.KILL_FILE), "broker_error": db.get("broker_error") or "",
        "settled": float(db.get("wb_settled_cash") or 0), "unsettled": float(db.get("wb_unsettled_cash") or 0),
        "buying_power": float(db.get("wb_buying_power") or 0), "net_liq": float(db.get("wb_net_liq") or 0),
        "balance_ts": db.get("wb_balance_ts"),
        "reconcile": db.get("reconcile_state") or "pending", "reconcile_detail": db.get("reconcile_detail") or "",
        "reconcile_last": db.get("reconcile_last") or "", "reconcile_ts": db.get("reconcile_ts"),
        "last_block": {"ts": lb[0], "symbol": lb[1], "why": lb[2]} if len(lb) == 3 else None,
        "rails": {"max_open": config.MAX_OPEN, "per_day": config.MAX_BUYS_PER_DAY, "loss": config.MAX_DAILY_LOSS,
                  "drift": config.MAX_PRICE_DRIFT_PCT, "sizing": config.SIZING},
        "orders": _safe(db, "SELECT ts, side, symbol, status, stage, fill_price, filled_qty, amount, qty, limit_price, "
                            "client_order_id, broker_order_id, note FROM orders ORDER BY id DESC LIMIT 40"),
    }


def state(db: DB):
    live = live_state(db)
    cash = float(db.get("cash", config.START_CASH))
    open_ = db.q("SELECT * FROM positions WHERE status='open' ORDER BY entry_ts DESC")
    closed = db.q("SELECT * FROM positions WHERE status='closed' ORDER BY exit_ts DESC LIMIT 100")
    mkt = sum(p["qty"] * (p["last"] or p["entry"]) for p in open_)
    realized = db.q("SELECT COALESCE(SUM(pnl),0) s, COUNT(*) n, "
                    "COALESCE(SUM(CASE WHEN pnl>0 THEN 1 ELSE 0 END),0) w FROM positions WHERE status='closed'")[0]
    eq = db.q("SELECT ts, equity FROM (SELECT * FROM equity ORDER BY ts DESC LIMIT 600) ORDER BY ts")
    unreal = sum(p["qty"] * ((p["last"] or p["entry"]) - p["entry"]) for p in open_)
    equity = live["net_liq"] if live["broker"] == "webull" else cash + mkt
    return {
        "live": live,
        "mock": config.MOCK,
        "market_open": prices.market_open(),
        "auth_error": db.get("auth_error"),
        "last_scout": db.get("last_scout"), "last_poll": db.get("last_poll"),
        "settings": {"start": config.START_CASH, "copy": config.COPY_SIZE, "stop": config.STOP_LOSS_PCT,
                     "watch": config.WATCH_COUNT, "period": config.SCOUT_PERIOD},
        "cash": cash, "equity": equity,
        "realized": realized["s"], "closed_n": realized["n"], "wins": realized["w"],
        "unrealized": unreal,
        "open": open_, "closed": closed,
        "pending": db.q("SELECT * FROM orders WHERE status='pending' ORDER BY id DESC"),
        "watchlist": db.q("SELECT * FROM watchlist WHERE active=1 ORDER BY score DESC"),
        "equity_curve": eq,
        "events": db.q("SELECT ts, level, msg FROM events ORDER BY id DESC LIMIT 80"),
        "sources": config.SOURCES,
        "form4_error": db.get("form4_error"), "form4_last_poll": db.get("form4_last_poll"),
        "insider_buys": _safe(db, "SELECT ticker, owner, role, txn_date, value, price FROM insider_buys "
                                  "ORDER BY id DESC LIMIT 40"),
        "signals": _safe(db, "SELECT ts, ticker, kind, detail FROM signals ORDER BY id DESC LIMIT 20"),
    }


def _safe(db, sql):
    try:
        return db.q(sql)
    except Exception:   # tables not created yet
        return []


PAGE = r"""<!doctype html><html><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>Stock Copy</title>
<style>
:root{--bg:#0e1116;--card:#161b22;--line:#262c36;--fg:#e6edf3;--mute:#8b949e;--up:#3fb950;--dn:#f85149;--acc:#58a6ff}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--fg);font:14px/1.45 system-ui,sans-serif}
main{max-width:1200px;margin:0 auto;padding:16px}
h1{font-size:18px;margin:0}h2{font-size:13px;text-transform:uppercase;letter-spacing:.06em;color:var(--mute);margin:0 0 8px}
.top{display:flex;gap:10px;align-items:center;flex-wrap:wrap;margin-bottom:14px}
.pill{font-size:12px;padding:2px 8px;border-radius:99px;border:1px solid var(--line);color:var(--mute)}
.pill.on{color:var(--up);border-color:var(--up)}.pill.warn{color:#d29922;border-color:#d29922}.pill.err{color:var(--dn);border-color:var(--dn)}
.tiles{display:grid;grid-template-columns:repeat(auto-fit,minmax(150px,1fr));gap:10px;margin-bottom:14px}
.tile,.card{background:var(--card);border:1px solid var(--line);border-radius:10px;padding:12px}
.tile .k{color:var(--mute);font-size:12px}.tile .v{font-size:22px;font-variant-numeric:tabular-nums;margin-top:2px}
.grid{display:grid;grid-template-columns:1fr 1fr;gap:14px}@media(max-width:820px){.grid{grid-template-columns:1fr}}
.card{margin-bottom:14px;overflow-x:auto}
table{width:100%;border-collapse:collapse;font-variant-numeric:tabular-nums}
th,td{text-align:left;padding:5px 6px;border-bottom:1px solid var(--line);white-space:nowrap}th{color:var(--mute);font-weight:500;font-size:12px}
td.r,th.r{text-align:right}.up{color:var(--up)}.dn{color:var(--dn)}.mute{color:var(--mute)}
.ev{font:12px ui-monospace,monospace;max-height:280px;overflow:auto}.ev div{padding:2px 0;border-bottom:1px solid var(--line)}
.ev .warn{color:#d29922}.ev .error{color:var(--dn)}
svg{width:100%;height:120px;display:block}
a{color:var(--acc)}
button.sell{background:transparent;color:var(--dn);border:1px solid var(--dn);border-radius:6px;padding:3px 10px;font:12px system-ui;cursor:pointer}
button.sell:hover{background:var(--dn);color:#fff}button.sell:disabled{opacity:.5}
.alert{display:none;margin:0 0 14px;padding:10px 12px;border-radius:10px;border:1px solid var(--dn);color:var(--dn);background:#2a1215}
.pill.big{font-weight:700;font-size:13px;padding:3px 10px}
#toast{position:fixed;left:50%;bottom:20px;transform:translateX(-50%);background:#30363d;color:var(--fg);padding:8px 14px;border-radius:8px;opacity:0;transition:opacity .2s;pointer-events:none}
</style></head><body><main>
<div class="top"><h1 id="title">Stock Copy · paper</h1><span id="pills"></span></div>
<div class="alert" id="alert"></div>
<div class="tiles" id="tiles"></div>
<div class="card"><h2>Equity</h2><svg id="curve" viewBox="0 0 600 120" preserveAspectRatio="none"></svg></div>
<div class="grid">
 <div class="card" id="watchcard"><h2>Watchlist (eToro traders)</h2><table id="watch"></table></div>
 <div class="card"><h2>Open positions</h2><table id="open"></table><div id="pend" class="mute"></div></div>
</div>
<div class="grid" id="insidergrid">
 <div class="card"><h2>Insider signals</h2><table id="sigs"></table></div>
 <div class="card"><h2>Recent insider buys (SEC Form 4)</h2><table id="ibuys"></table></div>
</div>
<div class="card" id="ordcard" style="display:none"><h2>Webull orders</h2><div class="mute" id="railinfo"></div><table id="orders"></table></div>
<div class="grid">
 <div class="card"><h2>Closed trades</h2><table id="closed"></table></div>
 <div class="card"><h2>Activity</h2><div class="ev" id="ev"></div></div>
</div>
<p class="mute" id="foot"></p>
</main><script>
const $=id=>document.getElementById(id);
const usd=(n,s)=>(s&&n>0?'+':'')+(n<0?'-':'')+'$'+Math.abs(n).toLocaleString(undefined,{minimumFractionDigits:2,maximumFractionDigits:2});
const pct=n=>(n>0?'+':'')+(n*100).toFixed(1)+'%';
const cls=n=>n>0?'up':n<0?'dn':'';
const t=s=>s?new Date(s).toLocaleString([], {month:'numeric',day:'numeric',hour:'numeric',minute:'2-digit'}):'—';
const from=r=>r.username==='form4'?'insiders':esc(r.username);
const esc=s=>String(s??'').replace(/[&<>"]/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c]));
function tbl(el,cols,rows,empty){el.innerHTML='<tr>'+cols.map(c=>`<th class="${c[2]||''}">${c[0]}</th>`).join('')+'</tr>'+
 (rows.length?rows.map(r=>'<tr>'+cols.map(c=>`<td class="${c[2]||''} ${c[3]?c[3](r):''}">${c[1](r)}</td>`).join('')+'</tr>').join('')
 :`<tr><td colspan="${cols.length}" class="mute">${empty}</td></tr>`)}
async function load(){
 let s;try{s=await (await fetch('api/state')).json()}catch(e){$('foot').textContent='Dashboard offline';return}
 const L=s.live, wb=L.broker==='webull';
 const p=[];if(s.mock)p.push('<span class="pill warn">MOCK DATA</span>');
 $('title').textContent='Stock Copy · '+(wb?(L.mode==='LIVE'?'live':'dry run'):'paper');
 if(wb){
  p.push(L.mode==='LIVE'?'<span class="pill big on">LIVE</span>':'<span class="pill big warn">DRY-RUN</span>');
  if(L.env!=='prod')p.push(`<span class="pill warn">${esc(L.env)}</span>`);
  p.push(L.reconcile==='mismatch'?'<span class="pill big err">RECONCILE MISMATCH</span>'
   :`<span class="pill ${L.reconcile==='ok'?'on':''}" title="${esc(L.reconcile_last)} ${t(L.reconcile_ts)}">reconcile ${esc(L.reconcile)}</span>`);
  if(L.kill)p.push('<span class="pill big err">KILL FILE - no buys</span>');
  if(L.broker_error)p.push(`<span class="pill err" title="${esc(L.broker_error)}">Webull offline</span>`);
  const a=[];if(L.reconcile==='mismatch')a.push('Reconcile mismatch, new buys stopped: '+esc(L.reconcile_detail)+'. Check the Webull app, then run <code>python3 main.py reconcile</code>.');
  if(L.broker_error)a.push('Webull: '+esc(L.broker_error));
  $('alert').innerHTML=a.join('<br>');$('alert').style.display=a.length?'block':'none';
  $('ordcard').style.display='';
  const lb=L.last_block;$('railinfo').innerHTML=`Rails: ${L.rails.max_open} open · ${L.rails.per_day} buys/day · $${L.rails.loss} daily loss · ${L.rails.drift}% drift · sizing ${esc(L.rails.sizing)}`+
   (lb?`<br>Last blocked: <b>${esc(lb.symbol)}</b> ${esc(lb.why)} <span class="mute">(${t(lb.ts)})</span>`:'');
  tbl($('orders'),[['When',r=>t(r.ts),'',()=>'mute'],['Side',r=>esc(r.side)],['Sym',r=>esc(r.symbol)],
   ['Status',r=>esc(r.status==='pending'?(r.stage==='sent'?'working':'queued'):r.status),'',r=>({filled:'up',partial:'up',rejected:'dn',skipped:'mute',dry_run:'mute'})[r.status]||''],
   ['Size',r=>r.amount>0?'$'+r.amount.toFixed(2):(r.qty?(+r.qty).toFixed(r.qty%1?4:0)+(r.limit_price?' @ '+r.limit_price.toFixed(2):''):'—'),'r'],
   ['Fill',r=>r.fill_price&&r.filled_qty?(+r.filled_qty).toFixed(4).replace(/\.?0+$/,'')+' @ '+r.fill_price.toFixed(2):'—','r'],
   ['Webull id',r=>r.broker_order_id?`<span title="${esc(r.client_order_id)}">${esc(r.broker_order_id)}</span>`:(r.client_order_id?`<span class="mute">${esc(r.client_order_id)}</span>`:'—')],
   ['Note',r=>esc((r.note||'').slice(0,70)),'',()=>'mute']],L.orders,'No orders yet');
 }
 p.push(`<span class="pill ${s.market_open?'on':''}">market ${s.market_open?'open':'closed'}</span>`);
 if(s.sources.includes('etoro'))p.push(s.auth_error?`<span class="pill err">eToro auth failing</span>`:`<span class="pill on">eToro</span>`);
 if(s.sources.includes('form4'))p.push(s.form4_error?`<span class="pill err" title="${esc(s.form4_error)}">SEC paused</span>`:`<span class="pill on">SEC Form 4</span>`);
 $('pills').innerHTML=p.join(' ');
 const hasE=s.sources.includes('etoro'), hasF=s.sources.includes('form4');
 $('watchcard').style.display=hasE?'':'none';
 $('insidergrid').style.display=hasF?'':'none';
 $('watchcard').parentElement.style.gridTemplateColumns=hasE?'':'1fr';
 const total=wb?s.realized+s.unrealized:s.equity-s.settings.start, wr=s.closed_n?s.wins/s.closed_n:0;
 $('tiles').innerHTML=[[wb?'Webull net value':'Equity',usd(s.equity),''],['Total P/L',usd(total,1),cls(total)],['Realized',usd(s.realized,1),cls(s.realized)],
  ['Unrealized',usd(s.unrealized,1),cls(s.unrealized)],...(wb?[['Settled cash',usd(L.settled),''],['Unsettled',usd(L.unsettled),'']]:[['Cash',usd(s.cash),'']]),['Open',s.open.length,''],
  ['Win rate',s.closed_n?(wr*100).toFixed(0)+'% of '+s.closed_n:'—','']]
  .map(([k,v,c])=>`<div class="tile"><div class="k">${k}</div><div class="v ${c}">${v}</div></div>`).join('');
 const e=s.equity_curve.map(r=>r.equity);
 if(e.length>1){const lo=Math.min(...e,s.settings.start),hi=Math.max(...e,s.settings.start),sp=(hi-lo)||1;
  const y=v=>115-(v-lo)/sp*110, x=i=>i/(e.length-1)*600;
  $('curve').innerHTML=`<line x1="0" x2="600" y1="${y(s.settings.start)}" y2="${y(s.settings.start)}" stroke="#30363d" stroke-dasharray="4 4"/>`+
  `<polyline fill="none" stroke="${e[e.length-1]>=s.settings.start?'#3fb950':'#f85149'}" stroke-width="2" vector-effect="non-scaling-stroke" points="${e.map((v,i)=>x(i)+','+y(v)).join(' ')}"/>`}
 else $('curve').innerHTML='<text x="8" y="60" fill="#8b949e" font-size="12">Not enough data yet</text>';
 tbl($('watch'),[['Trader',r=>`<a href="https://www.etoro.com/people/${esc(r.username)}" target="_blank" rel="noopener">${esc(r.username)}</a>`],
  ['Gain',r=>pct(r.gain),'r',r=>cls(r.gain)],['DD',r=>(r.drawdown*100).toFixed(0)+'%','r'],['Risk',r=>r.risk,'r'],
  ['Win',r=>(r.win_ratio??0).toFixed(0)+'%','r'],['US',r=>(r.us_pct*100).toFixed(0)+'%','r']],s.watchlist,'Run the scout to build a watchlist');
 tbl($('open'),[['Sym',r=>esc(r.symbol)],['From',from,'',()=>'mute'],['Entry',r=>r.entry.toFixed(2),'r'],
  ['Last',r=>(r.last??r.entry).toFixed(2),'r'],['P/L',r=>usd(r.qty*((r.last??r.entry)-r.entry),1),'r',r=>cls((r.last??r.entry)-r.entry)],
  ['P/L %',r=>pct((r.last??r.entry)/r.entry-1),'r',r=>cls((r.last??r.entry)-r.entry)],
  ['Opened',r=>t(r.entry_ts),'',()=>'mute'],
  ['',r=>s.pending.some(o=>o.side==='sell'&&o.username===r.username&&o.src_pid===r.src_pid)
     ?'<span class="mute">queued</span>'
     :`<button class="sell" data-id="${r.id}" data-sym="${esc(r.symbol)}">Sell all</button>`,'r']],s.open,'No open positions');
 $('pend').textContent=s.pending.length?`${s.pending.length} order(s) queued for market open: `+s.pending.map(o=>o.side+' '+o.symbol).join(', '):'';
 tbl($('sigs'),[['When',r=>t(r.ts),'',()=>'mute'],['Sym',r=>esc(r.ticker)],['Type',r=>esc(r.kind)],['Detail',r=>`<span title="${esc(r.detail)}">${esc(r.detail.length>60?r.detail.slice(0,60)+'…':r.detail)}</span>`,'',()=>'mute']],s.signals,'No insider signals yet');
 tbl($('ibuys'),[['Sym',r=>esc(r.ticker)],['Insider',r=>esc(r.owner.length>22?r.owner.slice(0,22)+'…':r.owner)],['Role',r=>esc(r.role.length>18?r.role.slice(0,18)+'…':r.role),'',()=>'mute'],['Date',r=>esc(r.txn_date)],['Value',r=>'$'+Math.round(r.value).toLocaleString(),'r']],s.insider_buys,'Waiting for Form 4 filings');
 tbl($('closed'),[['Sym',r=>esc(r.symbol)],['From',from,'',()=>'mute'],['Entry',r=>r.entry.toFixed(2),'r'],['Exit',r=>r.exit.toFixed(2),'r'],
  ['P/L',r=>usd(r.pnl,1),'r',r=>cls(r.pnl)],['P/L %',r=>pct(r.exit/r.entry-1),'r',r=>cls(r.pnl)],['Why',r=>esc(r.exit_reason),'',()=>'mute']],s.closed,'No closed trades yet');
 $('ev').innerHTML=s.events.map(v=>`<div class="${v.level}"><span class="mute">${t(v.ts)}</span> ${esc(v.msg)}</div>`).join('')||'<span class="mute">Nothing yet</span>';
 $('foot').textContent=`$${s.settings.start} start · $${s.settings.copy}/copy · ${s.settings.stop}% stop · scout ${s.settings.period} · last scout ${t(s.last_scout)} · last poll ${t(s.last_poll)}`;
}
document.addEventListener('click',async e=>{
 const b=e.target.closest('button.sell');if(!b)return;
 if(!confirm(`Sell all ${b.dataset.sym}?`))return;
 b.disabled=true;b.textContent='…';
 try{const r=await (await fetch('api/sell',{method:'POST',headers:{'Content-Type':'application/json','X-Stock-Copy':'1'},
   body:JSON.stringify({id:+b.dataset.id})})).json();toast(r.msg)}catch(err){toast('Sell failed')}
 load();
});
function toast(m){let d=$('toast');if(!d){d=document.createElement('div');d.id='toast';document.body.appendChild(d)}
 d.textContent=m;d.style.opacity=1;clearTimeout(d._t);d._t=setTimeout(()=>d.style.opacity=0,3000)}
load();setInterval(load,30000);
</script></body></html>"""


def serve(db: DB, broker=None):
    class H(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def do_POST(self):
            # custom header blocks cross-site form posts; dashboard is tailnet-only anyway
            if self.path != "/api/sell" or self.headers.get("X-Stock-Copy") != "1" or broker is None:
                self.send_error(403)
                return
            try:
                n = int(self.headers.get("Content-Length", "0"))
                pid = int(json.loads(self.rfile.read(n) or b"{}").get("id"))
                res = broker.manual_sell(pid)
            except Exception as e:
                res = {"ok": False, "msg": f"error: {e}"}
            body = json.dumps(res).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            if self.path.startswith("/api/state"):
                body, ctype = json.dumps(state(db), default=str).encode(), "application/json"
            elif self.path in ("/", "/index.html"):
                body, ctype = PAGE.encode(), "text/html; charset=utf-8"
            else:
                self.send_error(404)
                return
            self.send_response(200)
            self.send_header("Content-Type", ctype)
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

    srv = ThreadingHTTPServer((config.DASH_HOST, config.DASH_PORT), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv
