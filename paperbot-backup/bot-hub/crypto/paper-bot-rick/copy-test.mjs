#!/usr/bin/env node
// copy-test.mjs: what would copying a trader's Coinbase-listed trades have made, after Coinbase costs?
// Reads the trader's real fills from Hyperliquid, keeps the coins with a Coinbase US perp contract, rebuilds each
// trade from open to close, and scores it as a copy: from their entry, 0-5 minutes late, and joined halfway through.
// Use it to rank the watchlist and to vet a wallet before adding it.
//
//   node copy-test.mjs > copy-test.md                  the wallets in ./config.json, last 30 days
//   node copy-test.mjs 0xabc... 0xdef... > vet.md       any wallets (label one with 0xabc...=name)
//   node copy-test.mjs --days 60 ...                     a longer window (Hyperliquid keeps a wallet's last 10,000 fills)
// Takes a few minutes: requests are paced to stay well inside Hyperliquid's rate limit. Progress goes to stderr.
import fs from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import { fetchProducts } from './perps-sim.mjs';

const DIR = path.dirname(fileURLToPath(import.meta.url));
const args = process.argv.slice(2);
const dI = args.indexOf('--days'), DAYS = dI >= 0 ? +args.splice(dI, 2)[1] : 30;
let cfg = {}; try { cfg = JSON.parse(fs.readFileSync(path.join(DIR, 'config.json'), 'utf8')); } catch (e) {}
const short = a => a.slice(0, 6) + '…' + a.slice(-4);
const asked = args.length
  ? args.map(a => { const [addr, label] = a.split('='); const x = String(addr).trim().toLowerCase(); return { addr: x, label: label || short(x) }; })
  : (cfg.wallets || []).map(w => { const x = String(w.addr).trim().toLowerCase(); return { addr: x, label: w.label || short(x) }; });
const isAddr = a => /^0x[0-9a-f]{40}$/.test(a);
const badAddr = asked.filter(w => !isAddr(w.addr));
if (badAddr.length) console.error(`Not a wallet address, skipped: ${badAddr.map(w => w.addr).join(', ')} (expected 0x followed by 40 hex characters)`);
const wallets = asked.filter(w => isAddr(w.addr));
if (!wallets.length) { console.error('No valid wallets: pass addresses (0x…, optionally 0x…=name) or run it in a folder whose config.json has wallets.'); process.exit(1); }
const FEE = cfg.feePerContract ?? 0.20, SLIP = (cfg.slippageBps ?? 5) / 1e4;
const say = m => process.stderr.write(m + '\n');

// Hyperliquid, paced by request weight (limit 1200/min per IP; we stay near 600/min so the bots keep their share)
let budgetAt = Date.now();
async function hl(body, weight = 20) {
  const wait = budgetAt - Date.now(); if (wait > 0) await new Promise(r => setTimeout(r, wait));
  budgetAt = Math.max(Date.now(), budgetAt) + weight * 100;
  for (let i = 0; ; i++) {
    const r = await fetch('https://api.hyperliquid.xyz/info', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body), signal: AbortSignal.timeout(30000) });
    if (r.ok) return r.json();
    if (r.status === 429 && i < 4) { await new Promise(res => setTimeout(res, 15000 * (i + 1))); continue; }
    const why = (await r.text().catch(() => '')).replace(/\s+/g, ' ').slice(0, 160);
    throw new Error(`Hyperliquid HTTP ${r.status}${why ? ': ' + why : ''}`);
  }
}

// Coinbase contracts: live specs and prices; if Coinbase can't be reached, the bot's saved specs, then the Oct 2026 table
const FALLBACK = { BTC: 0.01, ETH: 0.1, SOL: 5, XRP: 500, NEAR: 500, ZCASH: 1, SUI: 500, ADA: 1000, HYPE: 10, XLM: 5000, ONDO: 1000, ENA: 5000,
  LINK: 50, AAVE: 5, HBAR: 5000, LTC: 5, '1000PEPE': 100000, DOGE: 5000, AVAX: 10, DOT: 100, BCH: 1, BNB: 1, '1000SHIB': 10000, PAXG: 1 };
let specs = {}, cbPrices = {}, specSource = 'Coinbase (live)';
try { ({ specs, prices: cbPrices } = await fetchProducts(cfg.productsUrl || undefined)); if (!Object.keys(specs).length) throw new Error('empty'); }
catch (e) {
  try { specs = JSON.parse(fs.readFileSync(path.join(DIR, 'state.json'), 'utf8')).specs || {}; if (!Object.keys(specs).length) throw new Error('none'); specSource = 'the bot’s saved Coinbase specs'; }
  catch (e2) { specs = Object.fromEntries(Object.entries(FALLBACK).map(([b, cs]) => [b + ' PERP', { contract_size: cs }])); specSource = 'built-in Oct 2026 contract table'; }
}
const cbName = c => { if (!c || c.startsWith('@') || c.includes(':')) return null; let b = c.replace(/^k(?=[A-Z])/, '1000'); b = { ZEC: 'ZCASH' }[b] || b; return specs[b + ' PERP'] ? b + ' PERP' : null; };
const mids = await hl({ type: 'allMids' }, 2);
const contractUsd = c => { const n = cbName(c); return specs[n].contract_size * (cbPrices[n] || +mids[c]); };
const costSide = c => SLIP + FEE / contractUsd(c);               // per side, as a share of position value
const cat = c => c.startsWith('@') ? 'spot' : c.includes(':') ? 'stocks' : cbName(c) ? 'cb' : 'other';

// ---------- fills -> trades ----------
async function fills(addr) {
  const start = Date.now() - DAYS * 864e5, seen = new Set(), out = [];
  let from = start;
  for (let page = 0; page < 6; page++) {
    const got = await hl({ type: 'userFillsByTime', user: addr, startTime: from, aggregateByTime: true }, 120);
    let n = 0; for (const f of got) { const id = f.tid + '|' + f.time; if (!seen.has(id)) { seen.add(id); out.push(f); n++; } }
    if (got.length < 2000 || !n) break;
    from = Math.max(...got.map(f => f.time));
  }
  return out.sort((a, b) => a.time - b.time);
}
function trades(fl) { // open-to-flat episodes per coin; a flip closes one and opens the other
  const cur = {}, done = [];
  for (const x of fl) {
    if (x.coin.startsWith('@') || x.coin.includes(':')) continue;
    const sp = +x.startPosition, q = (x.side === 'B' ? 1 : -1) * +x.sz, end = sp + q, px = +x.px;
    let e = cur[x.coin];
    if (!e) { if (Math.abs(sp) > 1e-9) continue; e = cur[x.coin] = { coin: x.coin, side: Math.sign(q), fills: [], start: x.time, peak: 0 }; }
    if (Math.abs(sp) > 1e-9 && Math.abs(end) > 1e-9 && Math.sign(end) !== Math.sign(sp)) {
      e.fills.push({ t: x.time, q: -sp, px }); e.end = x.time; done.push(e);
      cur[x.coin] = { coin: x.coin, side: Math.sign(end), fills: [{ t: x.time, q: end, px }], start: x.time, peak: Math.abs(end) * px }; continue;
    }
    e.fills.push({ t: x.time, q, px }); e.peak = Math.max(e.peak, Math.abs(end) * px);
    if (Math.abs(end) < 1e-9) { e.end = x.time; done.push(e); delete cur[x.coin]; }
  }
  return done;
}
// net return on deployed notional, each fill priced by priceAt(t, theirPx); from > 0 = join at that time instead
function score(e, priceAt, from = 0) {
  let pnl = 0, openN = 0, gross = 0, pos = 0;
  if (from) { pos = e.fills.filter(f => f.t < from).reduce((s, f) => s + f.q, 0); const p = priceAt(from); if (!p || Math.abs(pos) < 1e-12) return null;
              pnl -= pos * p; openN += Math.abs(pos) * p; gross += Math.abs(pos) * p; }
  for (const f of e.fills) { if (f.t < from) continue; const p = priceAt(f.t, f.px); if (!p) return null;
    pnl -= f.q * p; if (Math.abs(pos + f.q) > Math.abs(pos)) openN += Math.abs(f.q) * p; gross += Math.abs(f.q) * p; pos += f.q; }
  return openN ? pnl / openN - gross / openN * costSide(e.coin) : null;
}

// ---------- run ----------
const res = [], candles = {}, failed = [];
for (const w of wallets) {
  say(`${w.label}: fills…`);
  let fl, chs;
  try { fl = await fills(w.addr); chs = await hl({ type: 'clearinghouseState', user: w.addr }, 2); }
  catch (e) { say(`${w.label}: skipped (${e.message})`); failed.push({ w, why: e.message }); continue; }
  const av = +(chs.marginSummary || {}).accountValue || 0;
  const R = { cb: 0, other: 0, stocks: 0, spot: 0 }, U = { cb: 0, other: 0 }, book = { all: [0, 0], cb: [0, 0] };
  for (const f of fl) R[cat(f.coin)] += (+f.closedPnl || 0) - (+f.fee || 0);
  for (const a of chs.assetPositions || []) { const p = a.position, c = cat(p.coin), v = Math.abs(+p.positionValue), i = +p.szi > 0 ? 0 : 1;
    if (c === 'cb' || c === 'other') U[c] += +p.unrealizedPnl; book.all[i] += v; if (c === 'cb') book.cb[i] += v; }
  const eps = trades(fl).filter(e => cbName(e.coin));
  res.push({ w, fl, av, R, U, book, eps, days: fl.length ? (Date.now() - fl[0].time) / 864e5 : 0 });
}
for (const c of [...new Set(res.flatMap(r => r.eps.map(e => e.coin)))]) {
  say(`candles ${c}…`);
  try { candles[c] = (await hl({ type: 'candleSnapshot', req: { coin: c, interval: '5m', startTime: Date.now() - 18 * 864e5, endTime: Date.now() } }, 105)).map(k => [k.t, +k.c]); }
  catch (e) { candles[c] = []; }
}
const bar = (c, t) => { const a = candles[c]; if (!a || !a.length || t < a[0][0]) return null; let lo = 0, hi = a.length - 1;
  while (lo < hi) { const m = (lo + hi + 1) >> 1; if (a[m][0] <= t) lo = m; else hi = m - 1; } return a[lo][1]; }; // close of the 5m bar holding t

const med = a => { if (!a.length) return null; const s = [...a].sort((x, y) => x - y), m = s.length >> 1; return s.length % 2 ? s[m] : (s[m - 1] + s[m]) / 2; };
const mean = a => a.length ? a.reduce((x, y) => x + y, 0) / a.length : null;
const pc = x => x == null || !isFinite(x) ? '-' : (x >= 0 ? '+' : '') + (x * 100).toFixed(1) + '%';
const k$ = x => (x < 0 ? '-' : '') + '$' + (Math.abs(x) >= 1e6 ? (Math.abs(x) / 1e6).toFixed(1) + 'M' : (Math.abs(x) / 1e3).toFixed(0) + 'k');
for (const r of res) r.rows = r.eps.map(e => ({ e, net: score(e, (t, px) => px), late: score(e, t => bar(e.coin, t)),
  join: e.end - e.start > 36e5 ? score(e, (t, px) => px ?? bar(e.coin, t), e.start + (e.end - e.start) / 2) : null, hold: (e.end - e.start) / 36e5 }));

// ---------- report ----------
const L = [];
L.push(`# Copy test: copying each trader's Coinbase-listed trades, last ${DAYS} days`, '',
  `Each trade is rebuilt from the trader's fills (open to flat) on coins with a Coinbase US perp contract and scored as a copy: return on position value after $${FEE.toFixed(2)} per contract per side and ${(SLIP * 1e4).toFixed(0)} bps slippage. Contracts from ${specSource}. Run ${new Date().toISOString().slice(0, 16).replace('T', ' ')} UTC.`, '',
  '| Trader | Trades (per week) | Per trade: mean / median | Winners | Sum of trades | Longs / shorts (mean) | Their profit: Coinbase-listed / other / stocks | Flags |',
  '|---|---|---|---|---|---|---|---|');
const flagsOf = r => { const n = r.rows.map(x => x.net), f = [], pos = n.filter(x => x > 0).sort((a, b) => b - a), sumPos = pos.reduce((a, b) => a + b, 0);
  const tot = r.R.cb + r.R.other + r.R.stocks, L_ = r.rows.filter(x => x.e.side > 0).map(x => x.net), S_ = r.rows.filter(x => x.e.side < 0).map(x => x.net);
  if (n.length < 10) f.push('few trades');
  if (n.length && med(n) <= 0) f.push('median trade loses after costs');
  if (r.rows.length && med(r.rows.map(x => x.hold)) < 1) f.push('very short holds');
  if (tot > 0 && r.R.cb < tot / 2) f.push('most profit on coins Coinbase doesn’t list');
  if (pos.length >= 3 && (pos[0] + pos[1]) / sumPos >= 2 / 3) f.push('depends on 1–2 big wins');
  if (S_.length >= 3 && mean(S_) < 0 && mean(L_) > 0) f.push('shorts lose');
  if (L_.length >= 3 && mean(L_) < 0 && mean(S_) > 0) f.push('longs lose');
  return f.join('; ') || '-'; };
for (const r of [...res].sort((a, b) => b.rows.reduce((s, x) => s + x.net, 0) - a.rows.reduce((s, x) => s + x.net, 0))) {
  const n = r.rows.map(x => x.net), lo = r.rows.filter(x => x.e.side > 0).map(x => x.net), sh = r.rows.filter(x => x.e.side < 0).map(x => x.net);
  L.push(`| ${r.w.label} | ${n.length} (${(n.length / Math.max(r.days, 1) * 7).toFixed(1)}) | ${pc(mean(n))} / ${pc(med(n))} | ${n.filter(x => x > 0).length}/${n.length} | ${pc(n.reduce((a, b) => a + b, 0))} | ${pc(mean(lo))} (${lo.length}) / ${pc(mean(sh))} (${sh.length}) | ${k$(r.R.cb)} / ${k$(r.R.other)} / ${k$(r.R.stocks)} | ${flagsOf(r)} |`);
}
L.push('', '"Sum of trades" adds up the per-trade returns: what one equal-sized copy of every trade would have made. "Their profit" is what they realized in the window, by where it could be copied.', '');

L.push('## Delay and joining late (same trades in each row)', 'Late = each fill copied at the close of the 5-minute bar it happened in (0–5 minutes late). Joined halfway = entering at the midpoint of trades held over an hour, then following their fills. Hyperliquid keeps about 17 days of 5-minute bars, so older trades are left out of this table.', '',
  '| Trader | Trades | At their prices | 0–5 min late | Trades | From their entry | Joined halfway |', '|---|---|---|---|---|---|---|');
for (const r of res) { const a = r.rows.filter(x => x.late != null), b = r.rows.filter(x => x.join != null);
  L.push(`| ${r.w.label} | ${a.length} | ${pc(mean(a.map(x => x.net)))} | ${pc(mean(a.map(x => x.late)))} | ${b.length} | ${pc(mean(b.map(x => x.net)))} | ${pc(mean(b.map(x => x.join)))} |`); }
L.push('');

L.push('## Per trader');
for (const r of res) {
  const net = (b) => b[0] + b[1] ? pc((b[0] - b[1]) / (b[0] + b[1])) : '-';
  L.push('', `### ${r.w.label} (${r.w.addr})`,
    `Account ${k$(r.av)}. Fills cover ${r.days.toFixed(0)} days${r.days < DAYS - 1 ? (r.fl.length >= 9000 ? ' (Hyperliquid only keeps a wallet’s last 10,000 fills)' : ' (no earlier trades in the window)') : ''}. Open P&L now: ${k$(r.U.cb)} on Coinbase-listed coins, ${k$(r.U.other)} on others. Book net long ${net(r.book.all)}, Coinbase-listed part ${net(r.book.cb)}.`,
    `Median hold ${r.rows.length ? med(r.rows.map(x => x.hold)).toFixed(1) + 'h' : '-'}. Trades, biggest first: ` +
    (r.rows.slice().sort((a, b) => Math.abs(b.net) - Math.abs(a.net)).slice(0, 12).map(x => `${x.e.coin}${x.e.side > 0 ? ' long' : ' short'} ${pc(x.net)} (${x.hold.toFixed(0)}h)`).join(', ') || 'none'));
}
if (failed.length || badAddr.length) L.push('', '## Not scored',
  ...failed.map(f => `- ${f.w.label} (${f.w.addr}): ${f.why}`),
  ...badAddr.map(w => `- ${w.addr}: not a wallet address`));
L.push('', '## Reading this',
  '- Good fit: 10+ trades, positive median, profit mostly on Coinbase-listed coins, and not all from one or two trades.',
  '- A big gap between "From their entry" and "Joined halfway" means the edge is in their entries: keep the join budget small for them.',
  '- One month is a small sample, and a rising market flatters longs. Rerun monthly and compare.');
console.log(L.join('\n'));
