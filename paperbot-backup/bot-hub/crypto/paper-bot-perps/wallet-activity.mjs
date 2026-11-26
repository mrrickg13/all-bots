#!/usr/bin/env node
// wallet-activity.mjs: what are my wallets doing? Current positions plus their buys/sells over the last N hours,
// and, if state.json is here, how each of my copies compares with what the trader still holds.
//   node wallet-activity.mjs            last 48h, wallets from config.json
//   node wallet-activity.mjs 24         last 24h
//   node wallet-activity.mjs 72 0xabc…=name
import fs from 'node:fs';
const args = process.argv.slice(2), H = /^\d+$/.test(args[0] || '') ? +args.shift() : 48;
let cfg = {}, st = null;
try { cfg = JSON.parse(fs.readFileSync('config.json', 'utf8')); } catch {}
try { st = JSON.parse(fs.readFileSync('state.json', 'utf8')); } catch {}
const wallets = args.length ? args.map(a => { const [addr, label] = a.split('='); return { addr: addr.toLowerCase(), label: label || addr.slice(0, 6) }; }) : cfg.wallets || [];
const hl = async b => { const r = await fetch('https://api.hyperliquid.xyz/info', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(b), signal: AbortSignal.timeout(20000) }); if (!r.ok) throw new Error('HTTP ' + r.status); return r.json(); };
const k = x => { const a = Math.abs(x); return (x < 0 ? '-' : '') + '$' + (a >= 1e6 ? (a / 1e6).toFixed(2) + 'M' : a >= 1e3 ? (a / 1e3).toFixed(0) + 'k' : a.toFixed(0)); };
const ago = t => { const h = (Date.now() - t) / 36e5; return h < 1 ? Math.round(h * 60) + 'm ago' : h < 48 ? h.toFixed(0) + 'h ago' : (h / 24).toFixed(1) + 'd ago'; };
const since = Date.now() - H * 36e5;
for (const w of wallets) {
  const addr = String(w.addr).toLowerCase();
  let chs, fl;
  try { [chs, fl] = await Promise.all([hl({ type: 'clearinghouseState', user: addr }), hl({ type: 'userFillsByTime', user: addr, startTime: since, aggregateByTime: true })]); }
  catch (e) { console.log(`\n## ${w.label}: error ${e.message}`); continue; }
  const pos = (chs.assetPositions || []).map(a => a.position).filter(p => +p.szi);
  console.log(`\n## ${w.label} (${addr.slice(0, 6)}…${addr.slice(-4)})  ${pos.length} open, ${fl.length} fills in ${H}h${fl.length ? ', last ' + ago(Math.max(...fl.map(f => f.time))) : ''}`);
  // fills grouped per coin: opened / added / trimmed / closed
  const by = {};
  for (const f of fl) { if (f.coin.startsWith('@')) continue; const sp = +f.startPosition, q = (f.side === 'B' ? 1 : -1) * +f.sz, end = sp + q;
    const kind = Math.abs(sp) < 1e-9 ? 'opened' : Math.abs(end) < 1e-9 ? 'closed' : Math.sign(end) !== Math.sign(sp) ? 'flipped' : Math.abs(end) > Math.abs(sp) ? 'added' : 'trimmed';
    const b = by[f.coin] ||= { opened: 0, added: 0, trimmed: 0, closed: 0, flipped: 0, pnl: 0, last: 0, lastKind: '' };
    b[kind]++; b.pnl += +f.closedPnl || 0; if (f.time > b.last) { b.last = f.time; b.lastKind = kind; } }
  const acts = Object.entries(by).sort((a, b) => b[1].last - a[1].last);
  if (acts.length) console.log('  activity: ' + acts.slice(0, 12).map(([c, b]) => `${c} ${b.lastKind} ${ago(b.last)}` + (b.trimmed + b.closed ? ` (sold ${b.trimmed + b.closed}×, realized ${k(b.pnl)})` : '')).join('; '));
  else console.log('  activity: no trades in this window');
  for (const p of pos) {
    const mine = (st?.open || []).find(c => c.addr.toLowerCase() === addr && c.coin === p.coin);
    const cut = mine && mine.k ? ` | my copy ${mine.contracts} ${mine.name} (they now hold ${(Math.abs(+p.szi) * mine.k).toFixed(1)} contracts' worth)` : '';
    console.log(`  ${p.coin.padEnd(8)} ${+p.szi > 0 ? 'LONG ' : 'SHORT'} ${k(+p.positionValue).padStart(8)}  entry ${(+p.entryPx).toPrecision(6)}  P&L ${k(+p.unrealizedPnl)}${cut}`);
  }
}
