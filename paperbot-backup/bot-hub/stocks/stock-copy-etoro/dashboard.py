"""Tiny read-only dashboard: GET / (page) and GET /api/state (JSON)."""
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import config
import prices
import srtag
import tradergain
from db import DB


def state(db: DB):
    cash = float(db.get("cash", config.START_CASH))
    open_ = db.q("SELECT * FROM positions WHERE status='open' ORDER BY entry_ts DESC")
    closed = db.q("SELECT * FROM positions WHERE status='closed' ORDER BY exit_ts DESC LIMIT 100")
    mkt = sum(p["qty"] * (p["last"] or p["entry"]) for p in open_)
    realized = db.q("SELECT COALESCE(SUM(pnl),0) s, COUNT(*) n, "
                    "COALESCE(SUM(CASE WHEN pnl>0 THEN 1 ELSE 0 END),0) w FROM positions WHERE status='closed'")[0]
    bl = db.get("bench_last")
    bench_last = float(bl) if bl else None
    for p in open_:
        p["ret"] = (p["last"] or p["entry"]) / p["entry"] - 1
        p["vs"] = (p["ret"] - (bench_last / p["bench_entry"] - 1)) if bench_last and p.get("bench_entry") else None
    for p in closed:
        p["ret"] = p["exit"] / p["entry"] - 1
        p["vs"] = (p["ret"] - (p["bench_exit"] / p["bench_entry"] - 1)) \
            if p.get("bench_exit") and p.get("bench_entry") else None
    all_closed = db.q("SELECT * FROM positions WHERE status='closed'")
    for p in all_closed:
        p["ret"] = p["exit"] / p["entry"] - 1
        p["vs"] = (p["ret"] - (p["bench_exit"] / p["bench_entry"] - 1)) \
            if p.get("bench_exit") and p.get("bench_entry") else None
    eq = db.q("SELECT ts, equity FROM (SELECT * FROM equity ORDER BY ts DESC LIMIT 600) ORDER BY ts")
    return {
        "mock": config.MOCK,
        "market_open": prices.market_open(),
        "auth_error": db.get("auth_error"),
        "last_scout": db.get("last_scout"), "last_poll": db.get("last_poll"), "heartbeat": db.get("heartbeat"),
        "settings": {"start": config.START_CASH, "copy": config.COPY_SIZE, "sizing": config.COPY_SIZING, "stop": config.STOP_LOSS_PCT,
                     "sym_cap": config.MAX_SYMBOL_TOTAL, "grp_cap": config.MAX_GROUP_PCT,
                     "watch": config.WATCH_COUNT, "period": config.SCOUT_PERIOD},
        "cash": cash, "equity": cash + mkt,
        "realized": realized["s"], "closed_n": realized["n"], "wins": realized["w"],
        "unrealized": sum(p["qty"] * ((p["last"] or p["entry"]) - p["entry"]) for p in open_),
        "open": open_, "closed": closed,
        "pending": db.q("SELECT * FROM orders WHERE status='pending' ORDER BY id DESC"),
        "watchlist": db.q("SELECT * FROM watchlist WHERE active=1 ORDER BY score DESC"),
        "equity_curve": eq,
        "events": db.q("SELECT ts, level, msg FROM events ORDER BY id DESC LIMIT 80"),
        "sources": config.SOURCES,
        "bench": config.BENCH, "by_trader": _with_acct(db, by_trader(open_ + all_closed)),
        "trader_start": tradergain.start_date(db), "bench_since": _safe_call(tradergain.bench_since, db,
                                                                             tradergain.start_date(db)),
        "sizing": config.COPY_SIZING,
        "groups": groups(open_, cash + mkt),
        "sr": {"enabled": srtag.enabled(), "error": db.get("sr_error"),
               "total": srtag.summarize(open_ + all_closed, "sr_bucket"),
               "ex": srtag.summarize(open_ + all_closed, "sr_bucket_ex")},
        "form4_error": db.get("form4_error"), "form4_last_poll": db.get("form4_last_poll"),
        "insider_buys": _safe(db, "SELECT ticker, owner, role, txn_date, value, price FROM insider_buys "
                                  "ORDER BY id DESC LIMIT 40"),
        "signals": _safe(db, "SELECT ts, ticker, kind, detail FROM signals ORDER BY id DESC LIMIT 20"),
    }


def _mean(xs):
    xs = [x for x in xs if x is not None]
    return sum(xs) / len(xs) if xs else None


def by_trader(rows):
    """Per-source scorecard: closed at exit, open at last price; 'vs' = minus the benchmark."""
    out = {}
    for p in rows:
        out.setdefault(p["username"], []).append(p)
    res = [{"username": u, "n": len(v), "open": sum(p["status"] == "open" for p in v),
            "closed": sum(p["status"] == "closed" for p in v),
            "ret": _mean([p["ret"] for p in v]), "vs": _mean([p["vs"] for p in v]),
            "beat": (sum(p["vs"] > 0 for p in v if p["vs"] is not None) /
                     max(1, sum(p["vs"] is not None for p in v))),
            "pnl": sum(p["qty"] * ((p["exit"] or p["last"] or p["entry"]) - p["entry"]) for p in v),
            "cost": sum(p["qty"] * p["entry"] for p in v)}
           for u, v in out.items()]
    for r in res:      # $-weighted: what the copies made per $ put in (differs from avg once sizes vary)
        r["ret_dollar"] = r["pnl"] / r["cost"] if r["cost"] else None
    return sorted(res, key=lambda r: -r["n"])


def groups(open_, equity):
    g = {}
    for p in open_:
        k = p.get("grp") or "Other / unknown"
        g[k] = g.get(k, 0) + p["qty"] * (p["last"] or p["entry"])
    return sorted(({"group": k, "value": v, "pct": v / equity if equity else 0} for k, v in g.items()),
                  key=lambda r: -r["value"])


def _with_acct(db, rows):
    st = tradergain.start_date(db)
    for r in rows:
        r["acct"] = None if r["username"] == "form4" else _safe_call(tradergain.since, db, r["username"], st)
    return rows


def _safe_call(fn, *a):
    try:
        return fn(*a)
    except Exception:
        return None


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
.sr{display:inline-block;min-width:44px;text-align:center;font-size:11px;padding:1px 6px;border-radius:5px;border:1px solid var(--line);color:var(--mute)}
.sr.top{color:var(--up);border-color:var(--up)}.sr.bottom{color:var(--dn);border-color:var(--dn)}.sr.mid{color:var(--fg)}
.ev .warn{color:#d29922}.ev .error{color:var(--dn)}
svg{width:100%;height:120px;display:block}
a{color:var(--acc)}
button.sell{background:transparent;color:var(--dn);border:1px solid var(--dn);border-radius:6px;padding:3px 10px;font:12px system-ui;cursor:pointer}
button.sell:hover{background:var(--dn);color:#fff}button.sell:disabled{opacity:.5}
#toast{position:fixed;left:50%;bottom:20px;transform:translateX(-50%);background:#30363d;color:var(--fg);padding:8px 14px;border-radius:8px;opacity:0;transition:opacity .2s;pointer-events:none}
</style></head><body><main>
<div class="top"><h1>Stock Copy · paper</h1><span id="pills"></span></div>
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
<div class="grid">
 <div class="card"><h2>By trader <span class="mute" id="bylbl"></span></h2><table id="bytr"></table></div>
 <div class="card"><h2>Exposure by industry</h2><table id="grps"></table></div>
</div>
<div class="card" id="srcard" style="display:none"><h2>By SwingRank bucket at entry <span class="mute">· shadow test, trades not affected</span></h2>
 <div class="grid" style="margin:0"><div><div class="mute" style="font-size:12px;margin-bottom:4px">Total score</div><table id="srt"></table></div>
 <div><div class="mute" style="font-size:12px;margin-bottom:4px">Score without insider/smart-money pillar</div><table id="srx"></table></div></div>
 <p class="mute" style="font-size:12px;margin:8px 0 0" id="srnote"></p></div>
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
const srb=r=>r.sr_bucket==null?'<span class="mute">—</span>':`<span class="sr ${esc(r.sr_bucket).replace('/','')}" title="${r.sr_asof?'SwingRank '+esc(r.sr_asof):''}${r.sr_badges?' · '+esc(r.sr_badges):''}">${esc(r.sr_bucket)}${r.sr_pct!=null?' '+Math.min(99,Math.round(r.sr_pct*100)):''}</span>`;
function tbl(el,cols,rows,empty){el.innerHTML='<tr>'+cols.map(c=>`<th class="${c[2]||''}">${c[0]}</th>`).join('')+'</tr>'+
 (rows.length?rows.map(r=>'<tr>'+cols.map(c=>`<td class="${c[2]||''} ${c[3]?c[3](r):''}">${c[1](r)}</td>`).join('')+'</tr>').join('')
 :`<tr><td colspan="${cols.length}" class="mute">${empty}</td></tr>`)}
async function load(){
 let s;try{s=await (await fetch('api/state')).json()}catch(e){$('foot').textContent='Dashboard offline';return}
 const p=[];if(s.mock)p.push('<span class="pill warn">MOCK DATA</span>');
 p.push(`<span class="pill ${s.market_open?'on':''}">market ${s.market_open?'open':'closed'}</span>`);
 const lp=s.sources.includes('etoro')?s.last_poll:s.form4_last_poll, age=lp?(Date.now()-new Date(lp))/60000:1e9;
 p.push(age>30?`<span class="pill err">last poll ${lp?Math.round(age)+' min ago':'never'}</span>`:`<span class="pill on">polled ${Math.round(age)}m ago</span>`);
 if(s.sources.includes('etoro'))p.push(s.auth_error?`<span class="pill err">eToro auth failing</span>`:`<span class="pill on">eToro</span>`);
 if(s.sources.includes('form4'))p.push(s.form4_error?`<span class="pill err" title="${esc(s.form4_error)}">SEC paused</span>`:`<span class="pill on">SEC Form 4</span>`);
 $('pills').innerHTML=p.join(' ');
 const hasE=s.sources.includes('etoro'), hasF=s.sources.includes('form4');
 $('watchcard').style.display=hasE?'':'none';
 $('insidergrid').style.display=hasF?'':'none';
 $('watchcard').parentElement.style.gridTemplateColumns=hasE?'':'1fr';
 const total=s.equity-s.settings.start, wr=s.closed_n?s.wins/s.closed_n:0;
 $('tiles').innerHTML=[['Equity',usd(s.equity),''],['Total P/L',usd(total,1),cls(total)],['Realized',usd(s.realized,1),cls(s.realized)],
  ['Unrealized',usd(s.unrealized,1),cls(s.unrealized)],['Cash',usd(s.cash),''],['Open',s.open.length,''],
  ['Win rate',s.closed_n?(wr*100).toFixed(0)+'% of '+s.closed_n:'—','']]
  .map(([k,v,c])=>`<div class="tile"><div class="k">${k}</div><div class="v ${c}">${v}</div></div>`).join('');
 const e=s.equity_curve.map(r=>r.equity);
 if(e.length>1){const lo=Math.min(...e,s.settings.start),hi=Math.max(...e,s.settings.start),sp=(hi-lo)||1;
  const y=v=>115-(v-lo)/sp*110, x=i=>i/(e.length-1)*600;
  $('curve').innerHTML=`<line x1="0" x2="600" y1="${y(s.settings.start)}" y2="${y(s.settings.start)}" stroke="#30363d" stroke-dasharray="4 4"/>`+
  `<polyline fill="none" stroke="${e[e.length-1]>=s.settings.start?'#3fb950':'#f85149'}" stroke-width="2" vector-effect="non-scaling-stroke" points="${e.map((v,i)=>x(i)+','+y(v)).join(' ')}"/>`}
 else $('curve').innerHTML='<text x="8" y="60" fill="#8b949e" font-size="12">Not enough data yet</text>';
 tbl($('watch'),[['Trader',r=>`<a href="https://www.etoro.com/people/${esc(r.username)}" target="_blank" rel="noopener">${esc(r.username)}</a>`],
  [`Gain (${({CurrMonth:'MTD',CurrQuarter:'QTD',CurrYear:'YTD',OneMonthAgo:'~1 mo',TwoMonthsAgo:'~2 mo',ThreeMonthsAgo:'~3 mo',SixMonthsAgo:'~6 mo',OneYearAgo:'~12 mo',LastYear:'since Jan last yr',LastTwoYears:'2 yr'})[s.settings.period]||s.settings.period})`,r=>pct(r.gain),'r',r=>cls(r.gain)],['DD',r=>(r.drawdown*100).toFixed(0)+'%','r'],['Risk',r=>r.risk,'r'],
  ['Win',r=>(r.win_ratio??0).toFixed(0)+'%','r'],['US',r=>(r.us_pct*100).toFixed(0)+'%','r']],s.watchlist,'Run the scout to build a watchlist');
 tbl($('open'),[['Sym',r=>esc(r.symbol)],['From',from,'',()=>'mute'],['Size',r=>'$'+(r.qty*r.entry).toFixed(0),'r',()=>'mute'],['Entry',r=>r.entry.toFixed(2),'r'],
  ['Last',r=>(r.last??r.entry).toFixed(2),'r'],['P/L',r=>usd(r.qty*((r.last??r.entry)-r.entry),1),'r',r=>cls((r.last??r.entry)-r.entry)],
  ['P/L %',r=>pct((r.last??r.entry)/r.entry-1),'r',r=>cls((r.last??r.entry)-r.entry)],
  ['vs '+esc(s.bench),r=>r.vs==null?'—':pct(r.vs),'r',r=>cls(r.vs)],
  ...(s.sr.enabled?[['SR',srb]]:[]),
  ['Opened',r=>t(r.entry_ts),'',()=>'mute'],
  ['',r=>s.pending.some(o=>o.side==='sell'&&o.username===r.username&&o.src_pid===r.src_pid)
     ?'<span class="mute">queued</span>'
     :`<button class="sell" data-id="${r.id}" data-sym="${esc(r.symbol)}">Sell all</button>`,'r']],s.open,'No open positions');
 $('pend').textContent=s.pending.length?`${s.pending.length} order(s) queued for market open: `+s.pending.map(o=>o.side+' '+o.symbol).join(', '):'';
 tbl($('sigs'),[['When',r=>t(r.ts),'',()=>'mute'],['Sym',r=>esc(r.ticker)],['Type',r=>esc(r.kind)],['Detail',r=>`<span title="${esc(r.detail)}">${esc(r.detail.length>60?r.detail.slice(0,60)+'…':r.detail)}</span>`,'',()=>'mute']],s.signals,'No insider signals yet');
 tbl($('ibuys'),[['Sym',r=>esc(r.ticker)],['Insider',r=>esc(r.owner.length>22?r.owner.slice(0,22)+'…':r.owner)],['Role',r=>esc(r.role.length>18?r.role.slice(0,18)+'…':r.role),'',()=>'mute'],['Date',r=>esc(r.txn_date)],['Value',r=>'$'+Math.round(r.value).toLocaleString(),'r']],s.insider_buys,'Waiting for Form 4 filings');
 tbl($('closed'),[['Sym',r=>esc(r.symbol)],['From',from,'',()=>'mute'],['Entry',r=>r.entry.toFixed(2),'r'],['Exit',r=>r.exit.toFixed(2),'r'],
  ['P/L',r=>usd(r.pnl,1),'r',r=>cls(r.pnl)],['P/L %',r=>pct(r.exit/r.entry-1),'r',r=>cls(r.pnl)],['vs '+esc(s.bench),r=>r.vs==null?'—':pct(r.vs),'r',r=>cls(r.vs)],...(s.sr.enabled?[['SR',srb]]:[]),['Why',r=>esc(r.exit_reason),'',()=>'mute']],s.closed,'No closed trades yet');
 const showSr=s.sr.enabled||s.sr.total.some(r=>r.bucket!=='untagged');
 $('srcard').style.display=showSr?'':'none';
 if(showSr){const bc=[['Bucket',r=>`<span class="sr ${esc(r.bucket).replace('/','')}">${esc(r.bucket)}</span>`],
   ['Trades',r=>r.n+(r.open?` <span class="mute">(${r.open} open)</span>`:''),'r'],
   ['Avg',r=>pct(r.ret),'r',r=>cls(r.ret)],['Avg vs '+esc(s.bench),r=>r.vs==null?'—':pct(r.vs),'r',r=>cls(r.vs)],
   ['Beat',r=>r.beat==null?'—':(r.beat*100).toFixed(0)+'%','r'],['P/L',r=>usd(r.pnl,1),'r',r=>cls(r.pnl)]];
  tbl($('srt'),bc,s.sr.total,'No trades yet');tbl($('srx'),bc,s.sr.ex,'No trades yet');
  $('srnote').innerHTML=(s.sr.error?`<span class="dn">SwingRank unreachable: ${esc(s.sr.error)} — buys continue untagged, retried every 10 min.</span> `:'')+
   'Bucket = where SwingRank ranked the stock the night before the buy (top/mid/bottom third). Open trades count at today\'s price. Judge with closed trades, and only after 30+ per bucket.'}
 $('bylbl').textContent=`(vs = return minus ${s.bench} over the same days`+(hasE&&s.bench_since!=null?` · ${s.bench} since ${s.trader_start.slice(5).replace('-','/')}: ${pct(s.bench_since)}`:'')+')';
 tbl($('bytr'),[['Trader',from],['Trades',r=>r.n+(r.open?` <span class="mute">(${r.open} open)</span>`:''),'r'],
  ...(hasE?[[`Their acct since ${esc(s.trader_start.slice(5).replace('-','/'))}`,r=>r.acct==null?'<span class="mute">—</span>':pct(r.acct),'r',r=>cls(r.acct)],
   ['Copies $ret',r=>r.ret_dollar==null?'—':pct(r.ret_dollar),'r',r=>cls(r.ret_dollar)]]:[]),
  ['Avg',r=>r.ret==null?'—':pct(r.ret),'r',r=>cls(r.ret)],['Avg vs '+esc(s.bench),r=>r.vs==null?'—':pct(r.vs),'r',r=>cls(r.vs)],
  ['Beat '+esc(s.bench),r=>(r.beat*100).toFixed(0)+'%','r'],['P/L',r=>usd(r.pnl,1),'r',r=>cls(r.pnl)]],s.by_trader,'No trades yet');
 tbl($('grps'),[['Group',r=>esc(r.group)],['Value',r=>usd(r.value),'r'],
  ['% equity',r=>(r.pct*100).toFixed(0)+'%','r',r=>s.settings.grp_cap&&r.pct*100>s.settings.grp_cap&&r.group!=='Other / unknown'?'dn':'']],s.groups,'No open positions');
 $('ev').innerHTML=s.events.map(v=>`<div class="${v.level}"><span class="mute">${t(v.ts)}</span> ${esc(v.msg)}</div>`).join('')||'<span class="mute">Nothing yet</span>';
 $('foot').textContent=`$${s.settings.start} start · $${s.settings.copy}/copy${s.settings.sizing==='conviction'?' (conviction-sized)':''} · ${s.settings.stop}% stop · max ${s.settings.sym_cap||'∞'}/stock · ${s.settings.grp_cap||'∞'}% /industry · scout ${s.settings.period} · last scout ${t(s.last_scout)} · last poll ${t(s.last_poll)}`;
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
