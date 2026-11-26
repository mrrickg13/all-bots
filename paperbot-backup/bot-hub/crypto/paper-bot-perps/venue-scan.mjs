#!/usr/bin/env node
// venue-scan.mjs: which of a trader's trades can you actually copy, and where, and what would it have made?
// Routes each trade (open to flat, from their real Hyperliquid fills) to the cheapest venue you can use:
//   Coinbase perp (CDE)  longs and shorts, ~5 bps slippage + $0.20/contract per side
//   Coinbase spot        longs only, 0.6% fee + slippage per side (the spot bot's costs)
//   not copyable         coin on neither, or a short on a spot-only coin
// and reports, per trader, the net return of each route and how much more you capture by adding spot.
//
//   node venue-scan.mjs > venues.md                 wallets in ./config.json
//   node venue-scan.mjs 0xabc…=name 0xdef… > v.md   any wallets      --days 30
import fs from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import { fetchProducts } from './perps-sim.mjs';

const DIR = path.dirname(fileURLToPath(import.meta.url));
const args = process.argv.slice(2);
const dI = args.indexOf('--days'), DAYS = dI >= 0 ? +args.splice(dI, 2)[1] : 30;
let cfg = {}; try { cfg = JSON.parse(fs.readFileSync(path.join(DIR, 'config.json'), 'utf8')); } catch (e) {}
const short = a => a.slice(0, 6) + '…' + a.slice(-4);
const isAddr = a => /^0x[0-9a-f]{40}$/.test(a);
const wallets = (args.length ? args.map(a => { const [x, l] = a.split('='); return { addr: x.trim().toLowerCase(), label: l } })
  : (cfg.wallets || []).map(w => ({ addr: String(w.addr).trim().toLowerCase(), label: w.label })))
  .filter(w => isAddr(w.addr)).map(w => ({ ...w, label: w.label || short(w.addr) }));
if (!wallets.length) { console.error('No valid wallets: pass 0x… addresses or run where config.json has wallets.'); process.exit(1); }
const FEE = cfg.feePerContract ?? 0.20, SLIP = (cfg.slippageBps ?? 5) / 1e4, SPOT_FEE = (cfg.spotFeePct ?? 0.6) / 100;
const say = m => process.stderr.write(m + '\n');

let budgetAt = Date.now();
async function hl(body, weight = 20) {
  const wait = budgetAt - Date.now(); if (wait > 0) await new Promise(r => setTimeout(r, wait));
  budgetAt = Math.max(Date.now(), budgetAt) + weight * 100;
  for (let i = 0; ; i++) {
    const r = await fetch('https://api.hyperliquid.xyz/info', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body), signal: AbortSignal.timeout(30000) });
    if (r.ok) return r.json();
    if (r.status === 429 && i < 4) { await new Promise(res => setTimeout(res, 15000 * (i + 1))); continue; }
    throw new Error(`Hyperliquid HTTP ${r.status}`);
  }
}

// Coinbase perps (live), Coinbase spot list (live; built-in majors if unreachable)
const FALLBACK = { BTC: 0.01, ETH: 0.1, SOL: 5, XRP: 500, NEAR: 500, ZCASH: 1, SUI: 500, ADA: 1000, HYPE: 10, XLM: 5000, ONDO: 1000, ENA: 5000,
  LINK: 50, AAVE: 5, HBAR: 5000, LTC: 5, '1000PEPE': 100000, DOGE: 5000, AVAX: 10, DOT: 100, BCH: 1, BNB: 1, '1000SHIB': 10000, PAXG: 1 };
let specs = {}, cbPrices = {}, perpSrc = 'Coinbase (live)';
try { ({ specs, prices: cbPrices } = await fetchProducts(cfg.productsUrl || undefined)); if (!Object.keys(specs).length) throw 0; }
catch { specs = Object.fromEntries(Object.entries(FALLBACK).map(([b, cs]) => [b + ' PERP', { contract_size: cs }])); perpSrc = 'built-in table'; }
let spot = new Set(), spotSrc = 'Coinbase (live)';
try {
  const r = await fetch('https://api.exchange.coinbase.com/products', { signal: AbortSignal.timeout(20000) });
  if (!r.ok) throw 0;
  spot = new Set((await r.json()).filter(p => p.quote_currency === 'USD' && p.status === 'online' && !p.trading_disabled && !p.auction_mode).map(p => p.base_currency));
  if (spot.size < 50) throw 0;
} catch {
  spotSrc = 'built-in list of major coins (could not reach Coinbase; rerun on the Pi for the live list)';
  spot = new Set('BTC ETH SOL XRP ADA DOGE AVAX LINK DOT LTC BCH XLM HBAR SUI NEAR AAVE UNI ATOM APT ARB OP INJ TIA SEI RENDER FET WLD ONDO ENA PEPE SHIB TAO POL FIL ICP ETC ALGO CRV MKR LDO JUP PYTH WIF BONK TRUMP HYPE PAXG'.split(' '));
}
const base = c => { let b = c.replace(/^k(?=[A-Z])/, ''); return { ZEC: 'ZEC' }[b] || b; };           // kPEPE -> PEPE (spot); perps use 1000PEPE
const cbPerp = c => { if (!c || c.startsWith('@') || c.includes(':')) return null; let b = c.replace(/^k(?=[A-Z])/, '1000'); b = { ZEC: 'ZCASH' }[b] || b; return specs[b + ' PERP'] ? b + ' PERP' : null; };
const mids = await hl({ type: 'allMids' }, 2);
const perpCost = c => { const n = cbPerp(c); return SLIP + FEE / (specs[n].contract_size * (cbPrices[n] || +mids[c])); };
const spotCost = SPOT_FEE + SLIP;
const route = (coin, side) => cbPerp(coin) ? 'perp' : (side > 0 && spot.has(base(coin))) ? 'spot' : 'none';

async function fills(addr) {
  const out = [], seen = new Set(); let from = Date.now() - DAYS * 864e5;
  for (let p = 0; p < 6; p++) {
    const got = await hl({ type: 'userFillsByTime', user: addr, startTime: from, aggregateByTime: true }, 120); let n = 0;
    for (const f of got) { const id = f.tid + '|' + f.time; if (!seen.has(id)) { seen.add(id); out.push(f); n++; } }
    if (got.length < 2000 || !n) break; from = Math.max(...got.map(f => f.time));
  }
  return out.sort((a, b) => a.time - b.time);
}
function trades(fl) {
  const cur = {}, done = [];
  for (const x of fl) {
    if (x.coin.startsWith('@') || x.coin.includes(':')) continue;
    const sp = +x.startPosition, q = (x.side === 'B' ? 1 : -1) * +x.sz, end = sp + q, px = +x.px;
    let e = cur[x.coin];
    if (!e) { if (Math.abs(sp) > 1e-9) continue; e = cur[x.coin] = { coin: x.coin, side: Math.sign(q), fills: [], start: x.time }; }
    if (Math.abs(sp) > 1e-9 && Math.abs(end) > 1e-9 && Math.sign(end) !== Math.sign(sp)) {
      e.fills.push({ t: x.time, q: -sp, px }); e.end = x.time; done.push(e);
      cur[x.coin] = { coin: x.coin, side: Math.sign(end), fills: [{ t: x.time, q: end, px }], start: x.time }; continue;
    }
    e.fills.push({ t: x.time, q, px });
    if (Math.abs(end) < 1e-9) { e.end = x.time; done.push(e); delete cur[x.coin]; }
  }
  return done;
}
function ret(e, cost) { // net return on opened notional, at their prices
  let pnl = 0, open = 0, gross = 0, pos = 0;
  for (const f of e.fills) { pnl -= f.q * f.px; if (Math.abs(pos + f.q) > Math.abs(pos)) open += Math.abs(f.q) * f.px; gross += Math.abs(f.q) * f.px; pos += f.q; }
  return open ? pnl / open - gross / open * cost : null;
}
const med = a => { if (!a.length) return null; const s = [...a].sort((x, y) => x - y), m = s.length >> 1; return s.length % 2 ? s[m] : (s[m - 1] + s[m]) / 2; };
const mean = a => a.length ? a.reduce((x, y) => x + y, 0) / a.length : null;
const sum = a => a.reduce((x, y) => x + y, 0);
const pc = x => x == null || !isFinite(x) ? '-' : (x >= 0 ? '+' : '') + (x * 100).toFixed(1) + '%';

const res = [], failed = [];
for (const w of wallets) {
  say(`${w.label}: fills…`);
  try {
    const fl = await fills(w.addr), eps = trades(fl).filter(e => e.end);
    const rows = eps.map(e => { const r = route(e.coin, e.side), cost = r === 'perp' ? perpCost(e.coin) : spotCost;
      return { e, r, net: r === 'none' ? null : ret(e, cost), gross: ret(e, 0), hold: (e.end - e.start) / 36e5 }; }).filter(x => x.gross != null);
    res.push({ w, rows, days: fl.length ? (Date.now() - fl[0].time) / 864e5 : 0 });
  } catch (e) { say(`${w.label}: skipped (${e.message})`); failed.push({ w, why: e.message }); }
}

// ---------- delayed entry: join a trade only after it has been held D hours ----------
const DELAYS = [0, 1, 3, 6, 12];
const candles = {};
const needCoins = [...new Set(res.flatMap(r => r.rows.filter(x => x.r !== 'none' && x.hold >= 1).map(x => x.e.coin)))];
for (const c of needCoins) {
  say(`candles ${c}…`);
  try { candles[c] = (await hl({ type: 'candleSnapshot', req: { coin: c, interval: '1h', startTime: Date.now() - (DAYS + 2) * 864e5, endTime: Date.now() } }, 105)).map(k => [k.t, +k.c]); }
  catch { candles[c] = []; }
}
const bar = (c, t) => { const a = candles[c]; if (!a || !a.length || t < a[0][0]) return null; let lo = 0, hi = a.length - 1;
  while (lo < hi) { const m = (lo + hi + 1) >> 1; if (a[m][0] <= t) lo = m; else hi = m - 1; } return a[lo][1]; };
function joinRet(e, hrs, cost) { // enter hrs after their entry at that hour's bar close, then follow their later fills at their prices
  if (hrs === 0) return ret(e, cost);
  const T = e.start + hrs * 36e5; if (e.end <= T) return null;
  const pos0 = e.fills.filter(f => f.t <= T).reduce((s, f) => s + f.q, 0), p0 = bar(e.coin, T);
  if (!p0 || Math.abs(pos0) < 1e-12) return null;
  let pnl = -pos0 * p0, open = Math.abs(pos0) * p0, gross = open, pos = pos0;
  for (const f of e.fills) { if (f.t <= T) continue; pnl -= f.q * f.px; if (Math.abs(pos + f.q) > Math.abs(pos)) open += Math.abs(f.q) * f.px; gross += Math.abs(f.q) * f.px; pos += f.q; }
  return open ? pnl / open - gross / open * cost : null;
}
for (const r of res) for (const x of r.rows) if (x.r !== 'none') { const cost = x.r === 'perp' ? perpCost(x.e.coin) : spotCost; x.d = DELAYS.map(h => joinRet(x.e, h, cost)); }

const L = [`# Venue scan: where can each trader's trades be copied? Last ${DAYS} days`, '',
  `Each trade (open to flat) goes to Coinbase perps if the coin has a contract (${Object.keys(specs).length} contracts, ${perpSrc}), else Coinbase spot if it's a long on a listed coin (${spot.size} USD pairs, ${spotSrc}), else it's not copyable. Costs: perps ${(SLIP * 1e4).toFixed(0)} bps + $${FEE.toFixed(2)}/contract per side; spot ${(SPOT_FEE * 100).toFixed(1)}% + ${(SLIP * 1e4).toFixed(0)} bps per side. Returns are at their prices (no delay), on opened notional. Run ${new Date().toISOString().slice(0, 16).replace('T', ' ')} UTC.`, '',
  '| Trader | Trades | Perps: n, mean / median, sum | Spot longs: n, mean / median, sum | Not copyable: n, their gross sum | Sum, perps only | Sum, perps + spot | Verdict |', '|---|---|---|---|---|---|---|---|'];
const stat = rs => rs.length ? `${rs.length}, ${pc(mean(rs.map(x => x.net)))} / ${pc(med(rs.map(x => x.net)))}, ${pc(sum(rs.map(x => x.net)))}` : '0';
const verdicts = [];
for (const r of res) {
  const P = r.rows.filter(x => x.r === 'perp'), S = r.rows.filter(x => x.r === 'spot'), N = r.rows.filter(x => x.r === 'none');
  const sp = sum(P.map(x => x.net)), ss = sum(S.map(x => x.net)), both = sp + ss;
  const goodSpot = S.length >= 5 && mean(S.map(x => x.net)) > 0.005 && med(S.map(x => x.net)) > 0;
  const v = r.rows.length < 10 ? 'few trades' : goodSpot ? (sp > 0 ? 'copy on perps + spot' : 'spot adds the edge') : sp > 0 && P.length >= 8 ? (S.length < 5 ? 'perps only (little spot to copy)' : 'perps only (spot drags)') : both > 0 ? 'marginal' : 'skip';
  verdicts.push({ r, P, S, N, sp, ss, v });
  L.push(`| ${r.w.label} | ${r.rows.length} | ${stat(P)} | ${stat(S)} | ${N.length}, ${pc(sum(N.map(x => x.gross)))} | ${pc(sp)} | ${pc(both)} | ${v} |`);
}
L.push('', '"Sum" adds up per-trade returns: one equal-sized copy of every trade. Spot trades are long-only and pay ~1.3% round trip, so only trades that move more than that pay.', '');
L.push('## Spot longs by hold time (all traders)', '', '| Hold | Trades | Mean net | Median net | Winners |', '|---|---|---|---|---|');
const allS = verdicts.flatMap(v => v.S);
for (const [lo, hi, nm] of [[0, 1, '< 1h'], [1, 6, '1–6h'], [6, 24, '6–24h'], [24, 72, '1–3d'], [72, 1e9, '3d+']]) {
  const b = allS.filter(x => x.hold >= lo && x.hold < hi);
  L.push(`| ${nm} | ${b.length} | ${pc(mean(b.map(x => x.net)))} | ${pc(med(b.map(x => x.net)))} | ${b.filter(x => x.net > 0).length}/${b.length} |`);
}
L.push('', '## Coins that carry the spot edge', '');
const byCoin = {}; for (const x of allS) (byCoin[x.e.coin] ||= []).push(x.net);
const top = Object.entries(byCoin).map(([c, a]) => [c, a.length, sum(a)]).sort((a, b) => b[2] - a[2]);
L.push('Best: ' + (top.slice(0, 8).map(([c, n, s]) => `${c} ${pc(s)} (${n})`).join(', ') || 'none'), '', 'Worst: ' + (top.slice(-5).reverse().map(([c, n, s]) => `${c} ${pc(s)} (${n})`).join(', ') || 'none'));
const uncop = {}; for (const v of verdicts) for (const x of v.N) (uncop[x.e.coin + (x.e.side < 0 ? ' short' : '')] ||= []).push(x.gross);
const ut = Object.entries(uncop).map(([c, a]) => [c, a.length, sum(a)]).sort((a, b) => b[2] - a[2]).slice(0, 8);
L.push('', '## Biggest gross wins you can\'t copy (no Coinbase route)', '', ut.map(([c, n, s]) => `${c} ${pc(s)} (${n})`).join(', ') || 'none');

L.push('', '## Entering late: copy a trade only after it has been held N hours', '',
  'Same trades, entered N hours after the trader (at that hour\'s price), then following their later fills. Trades they close before N hours are missed. "Sum" is per-trade returns added up, so it shows what a delay keeps and what it loses.', '');
const allRows = res.flatMap(r => r.rows.filter(x => x.r !== 'none' && x.d));
for (const [nm, rt] of [['Coinbase spot (longs)', 'spot'], ['Coinbase perps', 'perp']]) {
  L.push(`### ${nm}`, '', '| Entry delay | Trades copied | Mean | Median | Winners | Sum |', '|---|---|---|---|---|---|');
  DELAYS.forEach((h, i) => { const b = allRows.filter(x => x.r === rt && x.d[i] != null).map(x => x.d[i]);
    L.push(`| ${h ? h + 'h' : 'at their entry'} | ${b.length} | ${pc(mean(b))} | ${pc(med(b))} | ${b.filter(x => x > 0).length}/${b.length} | ${pc(sum(b))} |`); });
  L.push('');
}
L.push('### By trader (sum at each delay: spot + perps)', '', '| Trader | ' + DELAYS.map(h => h ? h + 'h' : 'entry').join(' | ') + ' |', '|---|' + DELAYS.map(() => '---').join('|') + '|');
for (const r of res) { const rr = r.rows.filter(x => x.r !== 'none' && x.d);
  L.push(`| ${r.w.label} | ` + DELAYS.map((h, i) => { const b = rr.filter(x => x.d[i] != null).map(x => x.d[i]); return `${pc(sum(b))} (${b.length})`; }).join(' | ') + ' |'); }
if (failed.length) L.push('', '## Not scored', ...failed.map(f => `- ${f.w.label}: ${f.why}`));
L.push('', '## Reading this', '- "spot adds the edge" or "copy on perps + spot": add spot copying for that wallet.', '- Shorts on coins with no perp contract can\'t be copied anywhere on Coinbase; they show in the not-copyable column.', '- One month is a small sample. Rerun monthly.');
console.log(L.join('\n'));
