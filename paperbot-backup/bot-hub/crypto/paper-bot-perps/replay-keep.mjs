#!/usr/bin/env node
// replay-keep.mjs: what would past "trader nearly closed" exits have made under the keep-1-contract rule?
// For each copy the bot closed because a trader's profit-take rounded it to 0 contracts, this keeps 1 contract
// (when the trader still held >= keepUntilPct of their peak) and holds it until they really exited: under that
// share of their peak, flat, or flipped. Prices come from the trader's own fills. Read-only: state.json isn't changed.
//   node replay-keep.mjs > replay.md        (in ~/bot-hub/crypto/paper-bot-perps)
// Simplifications: ignores re-adds the trader made while we held the 1 contract, and funding on it.
import fs from 'node:fs';
const st = JSON.parse(fs.readFileSync('state.json', 'utf8'));
let cfg = {}; try { cfg = JSON.parse(fs.readFileSync('config.json', 'utf8')); } catch {}
const KEEP = (cfg.keepUntilPct ?? 20) / 100, FEE = 0.20;
const hl = async b => { for (let i = 0; ; i++) { const r = await fetch('https://api.hyperliquid.xyz/info', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(b), signal: AbortSignal.timeout(30000) });
  if (r.ok) return r.json(); if (i < 3) { await new Promise(r => setTimeout(r, 5000 * (i + 1))); continue; } throw new Error('HTTP ' + r.status); } };
const d = t => new Date(t).toISOString().slice(5, 16).replace('T', ' ');
const label = a => ((cfg.wallets || []).find(w => w.addr.toLowerCase() === a.toLowerCase()) || {}).label || a.slice(0, 6) + '…' + a.slice(-4);
const hlCoin = name => { const b = name.replace(/ PERP$/, ''); return b === 'ZCASH' ? 'ZEC' : b.startsWith('1000') ? 'k' + b.slice(4) : b; };
const fillsCache = {};
async function fills(addr, from) {
  if (fillsCache[addr] && fillsCache[addr].from <= from) return fillsCache[addr].fl;
  const out = [], seen = new Set(); let t = from;
  for (let p = 0; p < 10; p++) { const g = await hl({ type: 'userFillsByTime', user: addr, startTime: t, aggregateByTime: true }); let n = 0;
    for (const f of g) { const k = f.tid + '|' + f.time; if (!seen.has(k)) { seen.add(k); out.push(f); n++; } }
    if (g.length < 2000 || !n) break; t = Math.max(...g.map(f => f.time)); }
  out.sort((a, b) => a.time - b.time); fillsCache[addr] = { from, fl: out }; return out;
}
const near = st.closed.filter(p => /^trader nearly closed/.test(p.note || ''));
const earliest = {}; for (const p of near) earliest[p.addr] = Math.min(earliest[p.addr] ?? Infinity, p.openTime - 36e5);
const mids = await hl({ type: 'allMids' });
const rows = []; let delta = 0, stillOpen = 0;
for (const p of near) {
  const cs = st.specs[p.name].contract_size, coin = hlCoin(p.name);
  const fl = (await fills(p.addr, earliest[p.addr])).filter(f => f.coin === coin);
  const log = st.acct.log.filter(e => e[2] === p.name && /CLOSE/.test(e[1]) && Math.abs(e[0] - p.closeTime) < 120e3);
  const n = log.length ? log.at(-1)[4] : 1, fillPx = log.length ? log.at(-1)[5] : p.exit;
  const sizeAt = t => { let s = null; for (const f of fl) { if (f.time > t) { if (s == null) s = +f.startPosition; break; } s = +f.startPosition + (f.side === 'B' ? 1 : -1) * +f.sz; } return s ?? 0; };
  let peak = Math.abs(sizeAt(p.openTime));
  for (const f of fl) if (f.time >= p.openTime && f.time <= p.closeTime) peak = Math.max(peak, Math.abs(+f.startPosition), Math.abs(+f.startPosition + (f.side === 'B' ? 1 : -1) * +f.sz));
  const left = sizeAt(p.closeTime + 1);
  if (Math.sign(left) !== p.side || Math.abs(left) < KEEP * peak) { rows.push({ p, n, kept: false, why: `they were down to ${(Math.abs(left) / peak * 100).toFixed(0)}% of peak: same exit` }); continue; }
  let exit = null;
  for (const f of fl) { if (f.time <= p.closeTime) continue; const end = +f.startPosition + (f.side === 'B' ? 1 : -1) * +f.sz;
    if (Math.sign(end) !== p.side || Math.abs(end) < KEEP * peak) { exit = { t: f.time, px: +f.px }; break; } }
  const px = exit ? exit.px : +mids[coin], gain = p.side * cs * (px - fillPx);
  delta += gain; if (!exit) stillOpen++;
  rows.push({ p, n, kept: true, exit, px, gain, fillPx });
}
const $ = x => (x < 0 ? '-$' : '+$') + Math.abs(x).toFixed(2);
const L = ['# Replay: keep 1 contract until the trader really exits', '',
  `Past copies closed as "trader nearly closed", replayed with the new rule (keep 1 contract while they hold at least ${KEEP * 100}% of their peak). Exit prices are the trader's fills on Hyperliquid; positions they still hold are marked at the current price. Read-only.`, '',
  '| Wallet | Contract | Closed | Old P&L | Kept 1 until | Extra on that contract | New P&L |', '|---|---|---|---|---|---|---|'];
for (const r of rows) { const p = r.p;
  L.push(`| ${label(p.addr)} | ${p.name} ${p.side > 0 ? 'long' : 'short'} | ${d(p.closeTime)} | ${$(p.pnl)} | ${r.kept ? (r.exit ? d(r.exit.t) + ' @ ' + (+r.px).toPrecision(6) : 'still open, now ' + (+r.px).toPrecision(6)) : r.why} | ${r.kept ? $(r.gain) : '-'} | ${$(p.pnl + (r.kept ? r.gain : 0))} |`); }
const eq = st.acct.balance - st.acct.accrued; // realized side only
L.push('', `**${near.length} copies replayed, ${rows.filter(r => r.kept).length} would have kept a contract (${stillOpen} still open today). Net difference: ${$(delta)}.**`, '',
  'The trader may also have added back while you held the 1 contract; the bot would have followed those adds, which this replay leaves out, so real results could differ in either direction.');
console.log(L.join('\n'));
