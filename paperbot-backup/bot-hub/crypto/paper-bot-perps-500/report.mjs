#!/usr/bin/env node
// report.mjs: one file with everything the paper bot decided and why, for review.
// Usage: node report.mjs > report.md    (then attach report.md in the chat)
import fs from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
const DIR = path.dirname(fileURLToPath(import.meta.url));
const read = f => fs.readFileSync(path.join(DIR, f), 'utf8');
const cfg = JSON.parse(read('config.json'));
if (String(cfg.exchange || '').toLowerCase() === 'coinbase-cde') { await import('./report-perps.mjs'); process.exit(0); }
const st = JSON.parse(read('state.json'));
const rows = fs.existsSync(path.join(DIR, 'trades.csv')) ? parseCsv(read('trades.csv')) : [];
let mids = {};
try { mids = await (await fetch('https://api.hyperliquid.xyz/info', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: '{"type":"allMids"}' })).json(); } catch (e) {}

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
const pc = x => x == null || !isFinite(x) ? '-' : (x >= 0 ? '+' : '') + (x * 100).toFixed(1) + '%';
// Robinhood's cost is the spread setting; the bot values open positions the same way
const PERPS = cfg.exchange === 'coinbase-perps';
const fee = PERPS ? (cfg.perpFeePct ?? 0.02) : cfg.exchange === 'robinhood' ? (cfg.rhSpreadPct ?? 0.95) : (cfg.feePct ?? 0.6);
// value if closed now, after the exit fee (perps: margin + P&L + funding, same as the bot)
const posVal = p => { const m = p.mark || p.entry;
  if (!p.side) return p.qty * m * (1 - fee / 100);
  return Math.max(0, p.margin + p.side * p.qty * (m - p.entry) + (p.funding || 0) - Math.max(p.qty * m * fee / 100, cfg.perpMinFee ?? 0.15)); };
// Hyperliquid prices k-coins (kPEPE, kBONK…) per 1,000 tokens; exchange prices are per token
// Only applies when the exchange quotes per token (Coinbase); estimated quotes taken from Hyperliquid stay per 1,000.
const hlUnit = (coin, p) => /^k[A-Z0-9]+$/.test(String(coin || '')) && (!p || !p.entry || !p.theirEntry || p.theirEntry / p.entry > 100) ? 1000 : 1;
const maint = p => { const v = (cfg.perpMaintPcts || {})[p.sym]; return (v != null ? +v : (cfg.perpMaintPct ?? 5)) / 100; };
// lowest margin ratio the position reached (sampled each loop) vs its liquidation level
const lowMR = p => p.minMR == null ? '-' : `${(p.minMR * 100).toFixed(1)}% (liq ${(maint(p) * 100).toFixed(1)}%)`;
const openVal = st.open.reduce((s, p) => s + posVal(p), 0);
const equity = st.cash + openVal;
const days = (Date.now() - st.startedAt) / 864e5;
const L = [];
L.push(`# Paper bot report, ${new Date().toISOString().slice(0, 16).replace('T', ' ')} UTC`, '');
L.push(`Running ${days.toFixed(1)} days. Account ${$(equity)} on ${$(st.bankroll)} start (${$(equity - st.bankroll)}, ${pc(equity / st.bankroll - 1)}). Cash ${$(st.cash)}, ${st.open.length} open, ${st.closed.length} closed.`, '');
const { ntfyTopic, ntfyServer, wallets, ...settings } = cfg;
L.push('## Settings', '```', JSON.stringify(settings), '```', `Watchlist order: ${(wallets || []).map(w => nm(w.addr) + ' (' + w.addr + ')').join(', ')}`, '');

// per wallet
const W = {};
const g = a => W[a] ||= { closed: 0, pnl: 0, wins: 0, open: 0, openPnl: 0, skips: {}, moves: [] };
for (const p of st.closed) { const w = g(p.addr); w.closed++; w.pnl += p.pnl || 0; if (p.pnl > 0) w.wins++; if (p.theirRet != null) w.moves.push(Math.abs(p.theirRet)); }
const hurdle = 4 * fee / 100; // twice the round trip
const medA = a => { if (!a.length) return null; const s = [...a].sort((x, y) => x - y), m = s.length >> 1; return s.length % 2 ? s[m] : (s[m - 1] + s[m]) / 2; };
for (const p of st.open) { const w = g(p.addr); w.open++; w.openPnl += (p.realized || 0) + posVal(p) - p.cost; }
for (const r of rows.filter(r => r.action === 'SKIP')) { const w = g(r.wallet); const why = r.note.split(':')[0]; w.skips[why] = (w.skips[why] || 0) + 1; }
L.push('## By wallet', `Their typical move = median size of the trader's move on your closed copies. Below ${(hurdle * 100).toFixed(1)}% (twice your ${(2 * fee).toFixed(1)}% round trip), fees eat most wins: ⚠.`, '',
  '| Wallet | Closed | Win% | Closed P&L | Their typical move | Open | Open P&L | Skips |', '|---|---|---|---|---|---|---|---|');
for (const [a, w] of Object.entries(W).sort((x, y) => (y[1].pnl + y[1].openPnl) - (x[1].pnl + x[1].openPnl)))
  L.push(`| ${nm(a)} | ${w.closed} | ${w.closed ? Math.round(w.wins / w.closed * 100) + '%' : '-'} | ${$(w.pnl)} | ${w.moves.length ? `${(medA(w.moves) * 100).toFixed(1)}%${medA(w.moves) < hurdle ? ' ⚠' : ''} (${w.moves.length})` : '-'} | ${w.open} | ${$(w.openPnl)} | ${Object.entries(w.skips).map(([k, v]) => `${k} ×${v}`).join('; ') || '-'} |`);
L.push('');

L.push('## Open positions', `| Coin | Wallet | In | Your avg | Their entry | Now | P&L | Adds/trims | Held |${PERPS ? ' Lowest margin |' : ''}`, `|---|---|---|---|---|---|---|---|---|${PERPS ? '---|' : ''}`);
for (const p of st.open) L.push(`| ${p.sym}${p.side ? ` ${p.side > 0 ? 'long' : 'short'} ${p.lev}×` : ''} | ${nm(p.addr)} | ${$(p.cost)} | ${+p.entry.toPrecision(6)} | ${p.theirEntry != null ? +(p.theirEntry / hlUnit(p.coin, p)).toPrecision(6) : '-'} | ${p.mark ?? '-'} | ${$((p.realized || 0) + posVal(p) - p.cost)} | ${p.adds || 0}/${p.trims || 0} | ${((Date.now() - p.openTime) / 36e5).toFixed(1)}h |${PERPS ? ` ${lowMR(p)} |` : ''}`);
L.push('');

L.push('## Closed trades', `| Closed | Coin | Wallet | Put in | P&L | You | Them | Held |${PERPS ? ' Lowest margin |' : ''} Why |`, `|---|---|---|---|---|---|---|---|${PERPS ? '---|' : ''}---|`);
for (const p of st.closed.slice(-60)) L.push(`| ${new Date(p.closeTime).toISOString().slice(5, 16).replace('T', ' ')} | ${p.sym}${p.side ? ` ${p.side > 0 ? 'long' : 'short'} ${p.lev}×` : ''} | ${nm(p.addr)} | ${$(p.invested || p.cost)} | ${$(p.pnl)} | ${pc(p.ret)} | ${pc(p.theirRet)} | ${((p.closeTime - p.openTime) / 36e5).toFixed(1)}h |${PERPS ? ` ${lowMR(p)} |` : ''} ${p.note || ''} |`);
L.push('');

// ---------- liquidation risk (perps): how close positions came, by leverage ----------
if (PERPS) {
  const all = [...st.closed, ...st.open].filter(p => p.side);
  const tracked = all.filter(p => p.minMR != null);
  const exposure = st.open.filter(p => p.side).reduce((s, p) => s + p.qty * (p.mark || p.entry), 0) / Math.max(1, equity);
  L.push('## Liquidation risk', `Lowest margin ratio each position reached (equity ÷ notional, sampled each loop) against its liquidation level. "Close call" = got within 2× of it. Open exposure now: ${exposure.toFixed(2)}× equity${cfg.perpMaxExposure > 0 ? ` (cap ${cfg.perpMaxExposure}×)` : ''}. ${all.length - tracked.length} older position(s) have no data.`, '',
    '| Leverage | Positions | Liquidated | Close calls | Median lowest margin |', '|---|---|---|---|---|');
  const bucket = p => p.lev <= 3 ? 'a. 1–3×' : p.lev <= 5 ? 'b. 3–5×' : 'c. 5–10×';
  const G = {};
  for (const p of tracked) { const g = G[bucket(p)] ||= { n: 0, liq: 0, close: 0, mrs: [] };
    g.n++; g.mrs.push(p.minMR); if (/^LIQUIDATED/.test(p.note || '')) g.liq++; else if (p.minMR <= 2 * maint(p)) g.close++; }
  for (const [k, g] of Object.entries(G).sort((a, c) => a[0].localeCompare(c[0])))
    L.push(`| ${k.slice(3)} | ${g.n} | ${g.liq} | ${g.close} | ${(medA(g.mrs) * 100).toFixed(1)}% |`);
  if (!tracked.length) L.push('| - | 0 | - | - | - |');
  L.push('');
}

// ---------- buy scorecard: which kinds of buys made money after fees ----------
const buys = [
  ...st.closed.map(p => ({ ...p, done: true, inv: p.invested || p.cost, val: p.pnl })),
  ...st.open.map(p => ({ ...p, done: false, inv: p.invested || p.cost,
                         val: (p.realized || 0) + posVal(p) - p.cost }))];
const firstPx = b => b.firstPx ?? (b.adds ? null : b.entry); // older positions: entry is the first price unless they added
const vsEntry = b => firstPx(b) && b.theirEntry ? firstPx(b) / (b.theirEntry / hlUnit(b.coin, b)) - 1 : null;
const bucketEntry = b => { const v = vsEntry(b); if (v == null) return 'unknown';
  return v < -0.03 ? 'a. more than 3% below (their trade losing)' : v < 0 ? 'b. 0–3% below' : v <= 0.03 ? 'c. 0–3% above' : 'd. more than 3% above (chased)'; };
const bucketSize = b => { const u = b.invested || b.cost; return u < 25 ? 'a. $10–24' : u < 50 ? 'b. $25–49' : u < 100 ? 'c. $50–99' : 'd. $100+'; };
function scoreTable(title, keyFn) {
  const G = {};
  for (const b of buys) { const k = keyFn(b), g = G[k] ||= { n: 0, closed: 0, inv: 0, pnl: 0, wins: 0 };
    g.n++; g.inv += b.inv; g.pnl += b.val; if (b.done) g.closed++; if (b.val > 0) g.wins++; }
  L.push(`### ${title}`, '| Group | Buys (closed) | Money in | P&L after fees | Return | Making money |', '|---|---|---|---|---|---|');
  for (const [k, g] of Object.entries(G).sort((a, c) => a[0].localeCompare(c[0])))
    L.push(`| ${k.replace(/^[a-d]\. /, '')} | ${g.n} (${g.closed}) | ${$(g.inv)} | **${$(g.pnl)}** | ${pc(g.inv ? g.pnl / g.inv : null)} | ${g.wins}/${g.n} |`);
  L.push('');
}
if (buys.length) {
  L.push('## Buy scorecard: which buys made money', `P&L after fees for every buy, closed trades plus open ones valued at today's price. ${buys.filter(b => !b.done).length} of ${buys.length} are still open, so read the open-heavy rows as provisional.`, '');
  scoreTable('Joined their existing position vs copied a new one', b => b.joined ? 'Joined existing' : 'New position');
  scoreTable('Where you bought vs their entry', bucketEntry);
  scoreTable('Position size', bucketSize);
  scoreTable('By trader', b => nm(b.addr));
}

// what did each skip rule cost or save? price at skip vs now (long direction)
const firstSkip = {};
for (const r of rows.filter(r => r.action === 'SKIP')) { const why = r.note.split(':')[0]; const k = r.wallet + '|' + r.coin + '|' + why; if (!firstSkip[k]) firstSkip[k] = { ...r, why }; }
const byWhy = {};
for (const s of Object.values(firstSkip)) { const b = byWhy[s.why] ||= { n: 0, moves: [], ex: [] }; b.n++;
  const now = +mids[s.coin], then = +s.price;
  if (now > 0 && then > 0) { const m = now / then - 1; b.moves.push(m); b.ex.push(`${s.coin} ${pc(m)}`); } }
L.push('## Skip rules: what happened to prices after each skip', 'Move = Hyperliquid price now vs at the moment of the skip (a long would have made roughly this, before fees).', '', '| Rule | Skips | With price | Avg move since | Up / down | Examples |', '|---|---|---|---|---|---|');
for (const [why, b] of Object.entries(byWhy).sort((a, c) => c[1].n - a[1].n)) {
  const avg = b.moves.length ? b.moves.reduce((s, x) => s + x, 0) / b.moves.length : null;
  L.push(`| ${why} | ${b.n} | ${b.moves.length} | ${pc(avg)} | ${b.moves.filter(x => x > 0).length}/${b.moves.filter(x => x < 0).length} | ${b.ex.slice(0, 5).join(', ')} |`);
}
L.push('', '_Skips logged before this report version have no price, so they count but can’t be scored._', '');
if (st.errors?.length) L.push('## Recent errors', ...st.errors.slice(0, 10).map(e => '- ' + e), '');
L.push('## Last 40 log rows (trades.csv)', '```', 'time,action,label,coin,usd,pnl,cash,note', ...rows.slice(-40).map(r => [r.time.slice(5, 16), r.action, r.label, r.coin, r.usd, r.pnl, r.cash, r.note].join(',')), '```');
console.log(L.join('\n'));
