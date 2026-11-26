#!/usr/bin/env node
// source-probe.mjs: can the bot use dYdX and Drift/Velocity as signal sources from this machine?
// Checks: reachable from your IP (dYdX geo-blocks account data for the US), a way to find top traders,
// per-wallet fills/positions, and how many of their markets you can trade on Coinbase.
//   node source-probe.mjs                 (optionally: node source-probe.mjs dydx1abc...  to test one dYdX wallet)
import { fetchProducts } from './perps-sim.mjs';
const DY = 'https://indexer.dydx.trade/v4';
const out = [], ok = m => out.push('  OK    ' + m), no = m => out.push('  FAIL  ' + m), note = m => out.push('        ' + m);
async function get(u) {
  try { const r = await fetch(u, { signal: AbortSignal.timeout(20000) }); const t = await r.text(); let j = null; try { j = JSON.parse(t); } catch {}
    return { s: r.status, j, t: t.replace(/\s+/g, ' ').slice(0, 160) }; }
  catch (e) { return { s: 0, t: e.cause?.code || e.message }; }
}
let cbPerps = new Set(), cbSpot = new Set();
try { const { specs } = await fetchProducts(); cbPerps = new Set(Object.keys(specs).map(n => n.replace(' PERP', '').replace(/^1000/, '').replace('ZCASH', 'ZEC'))); } catch {}
try { const r = await get('https://api.exchange.coinbase.com/products'); cbSpot = new Set((r.j || []).filter(p => p.quote_currency === 'USD' && p.status === 'online').map(p => p.base_currency)); } catch {}
const overlap = bases => { const p = bases.filter(b => cbPerps.has(b)), s = bases.filter(b => !cbPerps.has(b) && cbSpot.has(b));
  return `${bases.length} markets: ${p.length} on Coinbase perps, ${s.length} more on Coinbase spot (long only), ${bases.length - p.length - s.length} not on Coinbase`; };

// ---------------- dYdX ----------------
out.push('dYdX indexer');
let r = await get(DY + '/height'); r.s === 200 ? ok(`reachable (block ${r.j?.height})`) : no(`unreachable: HTTP ${r.s} ${r.t}`);
r = await get(DY + '/perpetualMarkets');
if (r.s === 200) { const m = Object.values(r.j.markets || {}).filter(x => x.status === 'ACTIVE');
  const vol = m.reduce((s, x) => s + +x.volume24H, 0); ok(`markets: ${m.length} active, 24h volume $${(vol / 1e6).toFixed(0)}M`);
  const top = m.sort((a, b) => b.volume24H - a.volume24H); note('top by volume: ' + top.slice(0, 8).map(x => `${x.ticker} $${(x.volume24H / 1e6).toFixed(0)}M`).join(', '));
  note(overlap(m.map(x => x.ticker.split('-')[0]))); } else no(`markets: HTTP ${r.s} ${r.t}`);
// trader discovery: dYdX documents no leaderboard; try the undocumented ones the dYdX app has used
let addr = process.argv[2];
for (const p of ['/leaderboard/pnl?period=PERIOD_30D&limit=10', '/leaderboard/pnl?period=PERIOD_7D&limit=10', '/affiliates/snapshot?limit=10']) {
  r = await get(DY + p);
  if (r.s === 200) { const a = JSON.stringify(r.j).match(/dydx1[0-9a-z]{38}/g) || []; ok(`leaderboard ${p}: ${a.length} addresses`); note(r.t.slice(0, 150)); addr ||= a[0]; }
  else no(`leaderboard ${p}: HTTP ${r.s} ${r.t}`);
}
if (!addr) note('no address to test account endpoints; rerun with a dydx1… address from the dYdX app or a dashboard');
else {
  note('testing wallet ' + addr);
  for (const [nm, p] of [['subaccounts', `/addresses/${addr}`], ['positions', `/perpetualPositions?address=${addr}&subaccountNumber=0&status=OPEN`],
                         ['fills', `/fills?address=${addr}&subaccountNumber=0&limit=100`], ['pnl history', `/historical-pnl?address=${addr}&subaccountNumber=0&limit=50`]]) {
    r = await get(DY + p);
    if (r.s === 200) { const n = Object.values(r.j || {}).find(Array.isArray)?.length ?? '?'; ok(`${nm}: ${n} rows`); }
    else no(`${nm}: HTTP ${r.s} ${r.t}${r.s === 403 ? '  <- geo-blocked from this IP' : ''}`);
  }
}

// ---------------- Drift / Velocity ----------------
out.push('', 'Drift (now Velocity, relaunched Sept 21 2026)');
for (const [nm, u] of [['Drift data API', 'https://data.api.drift.trade/contracts'], ['Drift leaderboard', 'https://data.api.drift.trade/stats/leaderboard'],
                       ['Velocity site', 'https://velocity.exchange'], ['Velocity data API (guess)', 'https://data.api.velocity.exchange/contracts']]) {
  r = await get(u);
  if (r.s === 200) { ok(`${nm}: HTTP 200`); if (r.j) { const arr = Array.isArray(r.j) ? r.j : (r.j.contracts || r.j.data || r.j.leaderboard || []);
      note(Array.isArray(arr) ? `${arr.length} rows: ${JSON.stringify(arr[0] || {}).slice(0, 140)}` : r.t); } }
  else no(`${nm}: HTTP ${r.s} ${r.t}`);
}
console.log(out.join('\n'));
