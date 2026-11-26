// report-perps.mjs: review report for the Coinbase US perps (CDE) paper bot.
// Run through report.mjs (it hands over when config.json says "exchange": "coinbase-cde"):
//   node report.mjs > report.md
import fs from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import { PerpAccount, isIntraday } from './perps-sim.mjs';
const DIR = path.dirname(fileURLToPath(import.meta.url));
const read = f => fs.readFileSync(path.join(DIR, f), 'utf8');
const cfg = JSON.parse(read('config.json'));
const st = JSON.parse(read('state.json'));
const acct = new PerpAccount(0, st.specs || {}, st.acct);
const rows = fs.existsSync(path.join(DIR, 'trades.csv')) ? parseCsv(read('trades.csv')) : [];
let mids = {};
try { mids = await (await fetch('https://api.hyperliquid.xyz/info', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: '{"type":"allMids"}', signal: AbortSignal.timeout(15000) })).json(); } catch (e) {}

function parseCsv(t) {
  const out = []; const lines = t.trim().split('\n'); const head = lines.shift().split(',');
  for (const l of lines) { const cells = []; let cur = '', q = false;
    for (let i = 0; i < l.length; i++) { const c = l[i];
      if (q) { if (c === '"' && l[i + 1] === '"') { cur += '"'; i++; } else if (c === '"') q = false; else cur += c; }
      else if (c === '"') q = true; else if (c === ',') { cells.push(cur); cur = ''; } else cur += c; }
    cells.push(cur); out.push(Object.fromEntries(head.map((h, i) => [h, cells[i]]))); }
  return out;
}
const names = Object.fromEntries((cfg.wallets || []).map(w => [w.addr.toLowerCase(), w.label || w.addr.slice(0, 6) + '…' + w.addr.slice(-4)]));
const nm = a => names[(a || '').toLowerCase()] || (a ? a.slice(0, 6) + '…' + a.slice(-4) : '?');
const $ = n => (n < 0 ? '-' : '') + '$' + Math.abs(+n || 0).toFixed(2);
const pc = x => x == null || !isFinite(x) ? '-' : (x >= 0 ? '+' : '') + (x * 100).toFixed(2) + '%';
const med = a => { if (!a.length) return null; const s = [...a].sort((x, y) => x - y), m = s.length >> 1; return s.length % 2 ? s[m] : (s[m - 1] + s[m]) / 2; };
const side = p => p.side > 0 ? 'long' : 'short';
const fee = cfg.feePerContract ?? 0.20;
const now = Date.now(), eq = acct.equity(), days = (now - st.startedAt) / 864e5;
const markOf = p => acct.marks[p.name] ?? p.mark ?? p.entry, cs = p => (acct.specs[p.name] || {}).contract_size || 0;
const sliceN = p => p.contracts * cs(p) * markOf(p);  // this wallet's part of the contract's position
const openPnl = p => p.realized - p.openFees + (p.contracts ? p.side * p.contracts * cs(p) * (markOf(p) - p.entry) - p.contracts * fee : 0);
const fees = p => (p.openFees || 0) + (p.closeFees || 0);
// margin pools, same rules as the bot
const cap = (cfg.overnightBufferPct ?? 90) / 100 * eq, joinCapPct = cfg.maxJoinPct ?? 35;
const share = a => { const w = (cfg.wallets || []).find(x => x.addr.toLowerCase() === a), v = w && w.maxPct != null ? w.maxPct : (cfg.maxPerTraderPct ?? 30); return v > 0 ? v / 100 : 1; };
const cm = p => p.contracts && acct.specs[p.name] ? sliceN(p) * acct.rate(p.name, p.side > 0 ? 'long' : 'short', true) : 0;
const used = f => st.open.filter(f).reduce((a, p) => a + cm(p), 0);
const pctOf = (u, pool) => pool > 0 ? (u / pool * 100).toFixed(0) + '%' : '-';
const L = [];
L.push(`# Perps paper report (Coinbase CDE rules), ${new Date().toISOString().slice(0, 16).replace('T', ' ')} UTC`, '');
L.push(`Running ${days.toFixed(1)} days. Equity ${$(eq)} on ${$(st.bankroll)} start (${$(eq - st.bankroll)}, ${pc(eq / st.bankroll - 1)}). ${st.open.length} open, ${st.closed.length} closed. Funding settled ${$(-st.fundingPaid || 0)}.`);
L.push(`Margin now ${isIntraday(now) ? 'intraday' : 'overnight'}: ${(acct.requiredMargin(now) / eq * 100).toFixed(0)}% of equity; overnight need ${(acct.requiredMargin(now, true) / eq * 100).toFixed(0)}%. Thinnest cushion so far: equity ${st.lowCushion != null ? (st.lowCushion).toFixed(2) + '× required margin' : '-'}${st.lowCushionAt ? ' at ' + new Date(st.lowCushionAt).toISOString().slice(5, 16).replace('T', ' ') : ''} (below 1.00× = liquidation).`,
  `Margin pools: capacity ${$(cap)} (${cfg.overnightBufferPct ?? 90}% of equity). Joins use ${pctOf(used(p => p.joined), cap)} of it (budget ${joinCapPct}%), new trades ${pctOf(used(p => !p.joined), cap)}.`, '');
const { ntfyTopic, ntfyServer, wallets, ...settings } = cfg;
L.push('## Settings', '```', JSON.stringify(settings), '```', `Watchlist order (first in line gets margin first) and share of each pool: ${(wallets || []).map(w => `${nm(w.addr)} ${Math.round(share(w.addr.toLowerCase()) * 100)}%`).join(', ')}`, '');

// ---------- you vs them ----------
// Your return on notional splits into price move (entry timing) and fees; compare the move with theirs
const cl = st.closed.map(p => ({ ...p, before: (p.pnl + fees(p)) / p.invested, drag: fees(p) / p.invested }));
const paired = cl.filter(p => p.theirRet != null);
L.push('## You vs them', 'All returns are on notional (position value), so they compare directly with the trader’s price move. "Your move" is before fees; the gap is entry/exit timing.', '',
  '| Wallet | Closed | Their move (median) | Your move (median) | Timing gap | Fees (median) | Your net (median) |', '|---|---|---|---|---|---|---|');
const byW = {};
for (const p of paired) (byW[p.addr] ||= []).push(p);
for (const [a, ps] of Object.entries(byW))
  L.push(`| ${nm(a)} | ${ps.length} | ${pc(med(ps.map(p => p.theirRet)))} | ${pc(med(ps.map(p => p.before)))} | ${pc(med(ps.map(p => p.before - p.theirRet)))} | ${pc(med(ps.map(p => -p.drag)))} | ${pc(med(ps.map(p => p.ret)))} |`);
if (!paired.length) L.push('| - | 0 | - | - | - | - | - |');
L.push('', '### Longs vs shorts and joins vs new trades (net per trade, all closed copies)', '| Wallet | Longs: n, mean, win% | Shorts: n, mean, win% | New trades: n, mean | Joins: n, mean |', '|---|---|---|---|---|');
const grp = (a, f) => { const x = a.filter(f); return x.length ? `${x.length}, ${pc(x.reduce((s, p) => s + p.ret, 0) / x.length)}` : '0'; };
const win = (a, f) => { const x = a.filter(f); return x.length ? `, ${Math.round(x.filter(p => p.ret > 0).length / x.length * 100)}%` : ''; };
const byWall = {}; for (const p of cl) (byWall[p.addr] ||= []).push(p);
for (const [a, ps] of Object.entries(byWall))
  L.push(`| ${nm(a)} | ${grp(ps, p => p.side > 0)}${win(ps, p => p.side > 0)} | ${grp(ps, p => p.side < 0)}${win(ps, p => p.side < 0)} | ${grp(ps, p => !p.joined)} | ${grp(ps, p => p.joined)} |`);
if (!cl.length) L.push('| - | 0 | 0 | 0 | 0 |');
L.push('');

// ---------- per wallet ----------
const W = {};
const g = a => W[a] ||= { closed: 0, pnl: 0, wins: 0, open: 0, openPnl: 0, skips: {} };
for (const p of st.closed) { const w = g(p.addr); w.closed++; w.pnl += p.pnl; if (p.pnl > 0) w.wins++; }
for (const p of st.open) { const w = g(p.addr); w.open++; w.openPnl += openPnl(p); }
for (const r of rows.filter(r => r.action === 'SKIP')) { const w = g(r.wallet); const why = r.note.split(':')[0]; w.skips[why] = (w.skips[why] || 0) + 1; }
L.push('## By wallet', 'Margin columns: overnight margin this wallet’s copies use, as a share of the pool (new trades: all capacity; joins: the join budget) next to its allowed share.', '',
  '| Wallet | Share | New-trade margin | Join margin | Closed | Win% | Closed P&L | Open | Open P&L | Skips |', '|---|---|---|---|---|---|---|---|---|---|');
for (const [a, w] of Object.entries(W).sort((x, y) => (y[1].pnl + y[1].openPnl) - (x[1].pnl + x[1].openPnl)))
  L.push(`| ${nm(a)} | ${Math.round(share(a) * 100)}% | ${pctOf(used(p => p.addr === a && !p.joined), cap)} | ${pctOf(used(p => p.addr === a && p.joined), cap * joinCapPct / 100)} | ${w.closed} | ${w.closed ? Math.round(w.wins / w.closed * 100) + '%' : '-'} | ${$(w.pnl)} | ${w.open} | ${$(w.openPnl)} | ${Object.entries(w.skips).map(([k, v]) => `${k} ×${v}`).join('; ') || '-'} |`);
L.push('');

L.push('## Open positions', '| Contract | Wallet | Contracts | Notional | Your avg | Now | P&L after fees | Their share of account | Adds/trims | Held |', '|---|---|---|---|---|---|---|---|---|---|');
for (const p of st.open) L.push(`| ${p.name} ${side(p)} | ${nm(p.addr)} | ${p.contracts} | ${p.contracts ? $(sliceN(p)) : '-'} | ${+(+p.entry).toPrecision(6)} | ${p.mark != null ? +(+p.mark).toPrecision(6) : '-'} | ${$(openPnl(p))} | ${p.share != null ? (p.share * 100).toFixed(1) + '%' : '-'} | ${p.adds}/${p.trims} | ${((now - p.openTime) / 36e5).toFixed(1)}h |`);
L.push('');

L.push('## Closed trades', '| Closed | Contract | Wallet | Notional in | P&L | You (net) | Your move | Them | Fees | Held | Why |', '|---|---|---|---|---|---|---|---|---|---|---|');
for (const p of cl.slice(-60)) L.push(`| ${new Date(p.closeTime).toISOString().slice(5, 16).replace('T', ' ')} | ${p.name} ${side(p)} | ${nm(p.addr)} | ${$(p.invested)} | ${$(p.pnl)} | ${pc(p.ret)} | ${pc(p.before)} | ${pc(p.theirRet)} | ${$(fees(p))} | ${((p.closeTime - p.openTime) / 36e5).toFixed(1)}h | ${p.note || ''} |`);
L.push('');

// ---------- margin events ----------
const ev = k => rows.filter(r => k(r));
const trims = ev(r => r.action === 'TRIM' && /overnight margin trim/.test(r.note)), liqs = ev(r => r.action === 'LIQUIDATED');
const sized = ev(r => /sized \d+→\d+/.test(r.note || ''));
L.push('## Margin events', `- Overnight backstop trims: ${trims.length} contract(s), ${$(trims.reduce((s, r) => s + (+r.pnl || 0), 0))} realized`,
  `- Liquidations: ${liqs.length}${liqs.length ? ' (' + liqs.map(r => `${r.coin} ${$(+r.pnl)} ${r.note}`).join('; ') + ')' : ''}`,
  `- Entries sized down to fit: ${sized.length}${sized.length ? ' (' + sized.slice(-8).map(r => `${r.coin}: ${(r.note.match(/sized [^)]*\)/) || [''])[0]}`).join('; ') + ')' : ''}`, '');

// ---------- skip rules: what happened after each skip (in the trade's direction) ----------
const firstSkip = {};
for (const r of rows.filter(r => r.action === 'SKIP')) { const why = r.note.split(':')[0], k = r.wallet + '|' + r.coin + '|' + why; if (!firstSkip[k]) firstSkip[k] = { ...r, why }; }
const byWhy = {};
for (const s of Object.values(firstSkip)) { const b = byWhy[s.why] ||= { n: 0, moves: [], ex: [] }; b.n++;
  const nowPx = +mids[s.coin], then = +s.price, d = s.qty === 'short' ? -1 : 1;
  if (nowPx > 0 && then > 0) { const m = (nowPx / then - 1) * d; b.moves.push(m); b.ex.push(`${s.coin} ${s.qty || ''} ${pc(m)}`); } }
L.push('## Skip rules: what the skipped trade did afterwards', 'Move = Hyperliquid price now vs at the skip, in the trader’s direction (positive = the skipped trade would have gained, before fees).', '',
  '| Rule | Skips | Scored | Avg move since | Gained / lost | Examples |', '|---|---|---|---|---|---|');
for (const [why, b] of Object.entries(byWhy).sort((a, c) => c[1].n - a[1].n)) {
  const avg = b.moves.length ? b.moves.reduce((s, x) => s + x, 0) / b.moves.length : null;
  L.push(`| ${why} | ${b.n} | ${b.moves.length} | ${pc(avg)} | ${b.moves.filter(x => x > 0).length}/${b.moves.filter(x => x < 0).length} | ${b.ex.slice(0, 5).join(', ')} |`);
}
L.push('');
if (st.errors?.length) L.push('## Recent errors', ...st.errors.slice(0, 10).map(e => '- ' + e), '');
L.push('## Last 40 log rows (trades.csv)', '```', 'time,action,label,coin,qty,usd,pnl,equity,note',
  ...rows.slice(-40).map(r => [r.time.slice(5, 16), r.action, r.label, r.coin, r.qty, r.usd, r.pnl, r.cash, r.note].join(',')), '```');
console.log(L.join('\n'));
