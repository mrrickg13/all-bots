#!/usr/bin/env node
// paper-perps.mjs: paper copy trader for Coinbase US perpetual-style futures (-CDE), on the perps-sim engine.
// Started by paper-bot.mjs when config.json has "exchange": "coinbase-cde" (or run directly).
// Mirrors watched Hyperliquid traders, longs and shorts, under Coinbase's real rules: whole contracts,
// cross margin, intraday vs overnight margin, liquidation, hourly funding, per-contract fees.
// Sizing: each copy's notional = the trader's position as a share of THEIR account × YOUR equity × sizeScale,
// rounded to whole contracts, and only as many contracts as can be held overnight.
// From 15:55 ET it trims contracts (largest losers first) until overnight margin fits, so the bot holds
// overnight like the traders do instead of getting liquidated at 16:00. Places NO real orders.
import { makeHoldClock, confirmHoursOf } from './hold-confirm.mjs';
import { makeDecider } from './decide.mjs';
import { makeSignals } from './signals.mjs';
import { makeControls } from './controls.mjs';
import fs from 'node:fs';
import http from 'node:http';
import path from 'node:path';
import crypto from 'node:crypto';
import { fileURLToPath } from 'node:url';
import { PerpAccount, S as SIM, configure, fetchProducts, isIntraday, etParts } from './perps-sim.mjs';

const DIR = path.dirname(fileURLToPath(import.meta.url));
const CFG_PATH = path.resolve(process.argv[2] || path.join(DIR, 'config.json'));
const STATE_PATH = path.join(DIR, 'state.json');
const LOG_PATH = path.join(DIR, 'trades.csv');
const HL = 'https://api.hyperliquid.xyz/info';
const DEFAULTS = { bankroll: 4000, sizeScale: 1, intervalSec: 60, port: 8003, wallets: [], protected: [],
                   ntfyTopic: '', ntfyServer: 'https://ntfy.sh', notifySkips: false,
                   joinExisting: true, maxChasePct: 3, maxDipPct: 3, skipAvgDown: true, maxOpen: 15,
                   // Overnight margin capacity (overnightBufferPct of equity) is shared out in two pools:
                   //  - joins: positions a trader already held when the bot first watched them; together at most maxJoinPct
                   //  - new trades: everything else, limited by the account
                   // Each wallet's share (its "maxPct", else maxPerTraderPct) applies inside each pool, so a trader's old
                   // positions can't use up the room for its new trades.
                   maxPerTraderPct: 30, maxJoinPct: 35,
                   maxPositionPct: null,          // optional cap on one contract's total notional (all wallets' copies), % of equity
                   stackCopies: true,             // wallets on the same side of a contract share one position (each wallet's part tracked); false = first wallet only
                   overnightBufferPct: 90,        // overnight margin may use at most this % of equity
                   trimAt: '15:55',               // ET, weekdays: start the overnight trim backstop
                   intradayStart: '08:00', intradayEnd: '16:00', feePerContract: 0.20, slippageBps: 5,
                   fundingSettleHoursUtc: [0, 12] };

// ---------- config & state ----------
function loadCfg() {
  const c = JSON.parse(fs.readFileSync(CFG_PATH, 'utf8'));
  const out = { ...DEFAULTS, ...c,
    protected: (c.protected || []).map(x => String(typeof x === 'string' ? x : x.coin).toUpperCase()),
    wallets: (c.wallets || []).map(w => ({ addr: String(w.addr).toLowerCase(), label: w.label || '',
                                           maxPct: w.maxPct != null && w.maxPct !== '' ? +w.maxPct : null })) };
  configure(out);
  return out;
}
let cfg;
try { cfg = loadCfg(); } catch (e) { console.error(`Can't read ${CFG_PATH}: ${e.message}`); process.exit(1); }

const iso = (t = Date.now()) => new Date(t).toISOString();
function log(...a) { console.log(iso(), ...a); }

let st = fs.existsSync(STATE_PATH) ? JSON.parse(fs.readFileSync(STATE_PATH, 'utf8')) : null;
if (st && st.engine !== 'cde') { // state from the old perps mode can't carry over: archive it and start fresh
  const dir = path.join(DIR, 'archive', 'pre-cde-' + iso().slice(0, 16).replace(/[:T]/g, '-'));
  fs.mkdirSync(dir, { recursive: true });
  for (const f of [STATE_PATH, LOG_PATH]) if (fs.existsSync(f)) fs.renameSync(f, path.join(dir, path.basename(f)));
  log(`Old perps state archived to ${dir}; starting a fresh $${cfg.bankroll} account`);
  st = null;
}
if (!st) st = { engine: 'cde', startedAt: Date.now(), bankroll: cfg.bankroll, acct: null, specs: {}, open: [], closed: [],
                skips: {}, skipSeen: {}, ignored: {}, existing: {}, seen: {}, errors: [], eqHist: [], lastLoop: 0,
                fundingPaid: 0, lowCushion: null };
const HOLD = makeHoldClock(hl, st, m => log(m));
const SIG = makeSignals({ hl, dir: DIR, log: m => log(m) });
const CTL = makeControls({ hl, dir: DIR, log: m => log(m) });
const DEC = makeDecider({ hl, dir: DIR, log: m => log(m), signals: SIG });
const acct = new PerpAccount(st.bankroll, st.specs || {}, st.acct);
function save() { st.acct = acct.toJSON(); st.specs = acct.specs;
  fs.writeFileSync(STATE_PATH + '.tmp', JSON.stringify(st)); fs.renameSync(STATE_PATH + '.tmp', STATE_PATH); }

// ---------- helpers ----------
const sleep = ms => new Promise(r => setTimeout(r, ms));
const sgn = x => Math.abs(x) < 1e-12 ? 0 : Math.sign(x);
const short = a => a.slice(0, 6) + '…' + a.slice(-4);
const SIGW = { addr: 'rick-signal', label: 'Rick signal' };   // pseudo-wallet that owns Rick's own trade ideas
const nameOf = addr => addr === SIGW.addr ? SIGW.label : (cfg.wallets.find(w => w.addr === addr) || {}).label || short(addr);
const $ = (n, sign) => (n < 0 ? '-' : sign && n > 0 ? '+' : '') + '$' + Math.abs(n).toFixed(2);
const sideS = s => s > 0 ? 'long' : 'short';
function noteErr(msg) { log('ERROR', msg); st.errors.unshift(iso() + ' ' + msg); st.errors.length = Math.min(st.errors.length, 20); }
function csv(row) {
  if (!fs.existsSync(LOG_PATH)) fs.writeFileSync(LOG_PATH, 'time,action,wallet,label,coin,qty,price,usd,fee,pnl,cash,note\n');
  fs.appendFileSync(LOG_PATH, row.map(v => { v = String(v ?? ''); return /[,"\n]/.test(v) ? '"' + v.replace(/"/g, '""') + '"' : v; }).join(',') + '\n');
}
async function hl(body) {
  const r = await fetch(HL, { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body), signal: AbortSignal.timeout(15000) });
  if (r.status === 429) { const e = new Error('Hyperliquid rate limit (429)'); e.rateLimited = true; throw e; }
  if (!r.ok) throw new Error('Hyperliquid HTTP ' + r.status);
  return r.json();
}
async function notify(title, body, tags = '') {
  if (!cfg.ntfyTopic) return;
  try {
    const r = await fetch(`${cfg.ntfyServer.replace(/\/$/, '')}/${encodeURIComponent(cfg.ntfyTopic)}`, {
      method: 'POST', body, headers: { 'Title': title.replace(/[^\x20-\x7E]/g, ''), 'Tags': tags } });
    if (!r.ok) throw new Error('HTTP ' + r.status);
  } catch (e) { noteErr('Phone alert failed: ' + e.message); }
}

// Hyperliquid coin -> Coinbase contract: kPEPE -> 1000PEPE PERP, ZEC -> ZCASH PERP, BTC -> BTC PERP
const isPerp = c => !!c && !c.startsWith('@') && !c.startsWith('#') && !c.includes(':');
function cbName(coin) {
  if (!isPerp(coin)) return null;
  let base = coin.replace(/^k(?=[A-Z])/, '1000'); base = { ZEC: 'ZCASH' }[base] || base;
  const n = base + ' PERP';
  return acct.specs[n] ? n : null;
}
const symOf = name => name.replace(/ PERP$/, '');
let PRICES = {};   // Coinbase index prices, refreshed every loop
const contractUsd = (name, px) => acct.specs[name].contract_size * (px || PRICES[name]);
const equity = () => acct.equity();
const pnlLine = () => { const d = equity() - st.bankroll; return `Paper account: $${equity().toFixed(2)} (${$(d, true)} total)`; };
// open P&L of one copy after the exit fee it would pay
// Coinbase holds one net position per contract. When several wallets are on the same side, each copy is a slice of
// that position with its own contracts and entry, so P&L, trims and closes are attributed per wallet.
const markOf = p => acct.marks[p.name] ?? PRICES[p.name] ?? p.mark ?? p.entry;
const sliceNotional = p => p.contracts * acct.specs[p.name].contract_size * markOf(p);
const sliceUnreal = p => p.side * p.contracts * acct.specs[p.name].contract_size * (markOf(p) - p.entry);
const posPnl = p => p.realized - p.openFees + (p.contracts ? sliceUnreal(p) - p.contracts * SIM.feePerContract : 0);

// ---------- margin pools ----------
const capacity = () => (cfg.overnightBufferPct ?? 90) / 100 * equity();             // overnight margin we allow
const joinPool = () => Math.min(100, Math.max(0, cfg.maxJoinPct ?? 35)) / 100 * capacity();
const walletShare = addr => { const w = cfg.wallets.find(x => x.addr === addr), v = w && w.maxPct != null ? w.maxPct : cfg.maxPerTraderPct;
  return v > 0 ? Math.min(v, 100) / 100 : 1; };
const copyMargin = p => p.contracts && acct.specs[p.name] ? sliceNotional(p) * acct.rate(p.name, sideS(p.side), true) : 0; // overnight
const marginWhere = f => st.open.filter(f).reduce((a, p) => a + copyMargin(p), 0);
// largest n <= want that fits, checked in order: the account (capacity), the join pool (joined copies only),
// then this wallet's share of its pool. Returns { n, limit } where limit names what capped it.
function fitOvernight(name, side, want, price, now, addr, joined) {
  const C = capacity(), base = acct.requiredMargin(now, true), J = joinPool();
  const pool = joined ? J : C, used = joined ? marginWhere(p => p.joined) : 0;
  const tCap = walletShare(addr) * pool, tUsed = marginWhere(p => p.addr === addr && !!p.joined === !!joined);
  const per = contractUsd(name, acct.fill(price, side === 'long')) * acct.rate(name, side, true) + SIM.feePerContract;
  const room = (cap, u) => Math.floor((cap - u) / per); // whole contracts that still fit under each limit
  let n = want, limit = null;
  for (const [l, r] of [['account', room(C, base)], ['join', joined ? room(J, used) : Infinity], ['trader', room(tCap, tUsed)]])
    if (r < n) { n = r; limit = l; }
  return { n: Math.max(0, n), limit };
}
const limitS = l => ({ account: 'overnight margin', join: 'join budget', trader: 'wallet share' })[l] || l;

// ---------- skips ----------
let SKIP_SIDE = 0; // side of the trade being considered; logged so the report can score skipped shorts correctly
function countSkip(w, coin, why, detail) {
  st.skips[why] = (st.skips[why] || 0) + 1;
  csv([iso(), 'SKIP', w.addr, nameOf(w.addr), coin, SKIP_SIDE > 0 ? 'long' : SKIP_SIDE < 0 ? 'short' : '', MIDS[coin] || '', '', '', '', equity().toFixed(2), `${why}${detail && detail !== why ? ': ' + detail : ''}`]);
  log('skip', nameOf(w.addr), coin, '-', detail || why);
  if (cfg.notifySkips) notify(`Skipped ${coin}`, `${nameOf(w.addr)} holds ${coin}. Not copied: ${detail || why}.`, 'fast_forward');
}
function skipOnce(w, coin, why, detail) { // each reason once per position, even if reasons alternate
  const k = w.addr + '|' + coin, seen = String(st.skipSeen[k] || '').split('\n').filter(Boolean);
  if (seen.includes(why)) return;
  st.skipSeen[k] = [...seen, why].join('\n');
  countSkip(w, coin, why, detail);
  CTL.shadowSkip(st, { label: nameOf(w.addr), coin, side: SKIP_SIDE, why });   // controls: follow what the skipped copy would have done
}

// ---------- trading ----------
async function enter(w, coin, t, av, joining, confirmed = false) {
  const name = cbName(coin), side = sgn(t.szi), sd = sideS(side);
  SKIP_SIDE = side;
  if (!isPerp(coin)) return skipOnce(w, coin, 'Not a crypto perp');
  if (!name) return skipOnce(w, coin, 'No Coinbase contract');
  if (cfg.protected.includes(symOf(name))) return skipOnce(w, coin, 'Do not touch');
  const held = st.open.filter(p => p.name === name && p.contracts > 0), other = held.find(p => p.side !== side);
  if (other) return skipOnce(w, coin, 'Contract held the other way', `copying ${nameOf(other.addr)} ${sideS(other.side)} on ${name}; Coinbase nets one position per contract, so an opposite copy would cancel it`);
  if (held.length && cfg.stackCopies === false) return skipOnce(w, coin, 'Contract already held', `already copying ${nameOf(held[0].addr)} on ${name} (stackCopies is off)`);
  const contractsHeld = new Set(st.open.filter(p => p.contracts > 0).map(p => p.name)).size;  // stacking onto a held contract doesn't use a new slot
  if (!held.length && contractsHeld >= cfg.maxOpen) return skipOnce(w, coin, 'Max open positions', `already holding ${contractsHeld} different contracts (maxOpen ${cfg.maxOpen})`);
  const hlMark = t.value / Math.abs(t.szi), up = t.entry > 0 ? (hlMark / t.entry - 1) * side : 0; // + = in their favor
  const [fav, unfav] = side > 0 ? ['above', 'below'] : ['below', 'above'];
  if (!confirmed && cfg.maxChasePct != null && up * 100 > cfg.maxChasePct)
    return skipOnce(w, coin, 'Price already ran past their entry', `price already ${(up * 100).toFixed(1)}% ${fav} their entry`);
  if (!confirmed && cfg.maxDipPct != null && up * 100 < -cfg.maxDipPct)
    return skipOnce(w, coin, 'Price already against their entry', `price already ${(-up * 100).toFixed(1)}% ${unfav} their entry (their trade is losing)`);
  const px = PRICES[name];
  if (!(px > 0)) return skipOnce(w, coin, 'No Coinbase price');
  // their position as a share of their account, applied to ours
  if (!(av >= 1000)) return skipOnce(w, coin, 'Can’t size: their account is under $1k', (w.sizeBy ?? cfg.sizeBy) === 'perps' ? 'they likely trade from spot collateral; drop "sizeBy": "perps" to size by their whole account' : 'account value unavailable or under $1k');
  const share = t.value / av;
  // Rick v2: skip the trader's biggest bets (> maxLeaderSharePct of their account); copies of those did worse in every test
  if (cfg.maxLeaderSharePct > 0 && share * 100 > cfg.maxLeaderSharePct)
    return skipOnce(w, coin, 'Big bet by trader', `their position is ${(share * 100).toFixed(1)}% of their account; Rick skips bets over ${cfg.maxLeaderSharePct}%`);
  const scale = +(w.sizeScale ?? cfg.sizeScale ?? 1) || 1; // per wallet: "sizeScale": 3 triples that wallet's copies
  let targetUsd = share * equity() * scale;
  const heldUsd = held.reduce((a, p) => a + sliceNotional(p), 0);
  let atCap = false;
  if (cfg.maxPositionPct > 0) { const room = cfg.maxPositionPct / 100 * equity() - heldUsd; if (targetUsd > room) { targetUsd = Math.max(0, room); atCap = held.length > 0; } }
  const per = contractUsd(name, px), want = Math.round(targetUsd / per);
  if (want < 1 && atCap) return skipOnce(w, coin, 'Contract at size cap', `${name} already $${heldUsd.toFixed(0)} across ${held.map(p => nameOf(p.addr)).join(', ')}; cap is ${cfg.maxPositionPct}% of equity`);
  if (want < 1) return skipOnce(w, coin, 'Under one contract', `their ${(share * 100).toFixed(1)}% share${scale !== 1 ? ` × ${scale}` : ''} = $${targetUsd.toFixed(0)}, one ${name} contract is $${per.toFixed(0)}`);
  const now = Date.now(), { n, limit } = fitOvernight(name, sd, want, px, now, w.addr, joining);
  const sharePct = Math.round(walletShare(w.addr) * 100);
  if (n < 1) return limit === 'join'
    ? skipOnce(w, coin, 'Join budget used', `joined positions already use the ${cfg.maxJoinPct}% of overnight margin kept for joins; the rest is for new trades`)
    : limit === 'trader'
    ? skipOnce(w, coin, joining ? 'Wallet join share used' : 'Wallet share used', `this wallet’s ${joining ? 'joined' : 'new'} copies already use its ${sharePct}% of the ${joining ? 'join budget' : 'overnight margin capacity'}`)
    : skipOnce(w, coin, 'Won’t fit overnight margin', `${want} contract(s) ($${(want * per).toFixed(0)}) would push overnight margin past ${cfg.overnightBufferPct}% of equity`);
  // decision layer (decide.mjs): scored once per position, only for copies that passed every check above
  const dk = w.addr + '|' + coin; st.decided ||= {};
  let dec = st.decided[dk];
  if (!dec || dec.side !== side) {
    try { dec = await DEC.decide({ cfg, w, coin, side, name, st, equity: equity(), notional: sliceNotional }); }
    catch (e) { noteErr('Decision layer: ' + e.message); dec = null; }
    if (dec) { dec.side = side; st.decided[dk] = dec; }
  }
  if (cfg.skipCrowdedSide && dec && dec.f && dec.f.crowdSame === 1)
    return skipOnce(w, coin, 'Crowded side', `funding on ${coin} is ${dec.f.fundZ} std devs ${side > 0 ? 'above' : 'below'} its 60-day norm, so ${sd}s are crowded; copies on the crowded side did worse in testing`);
  const enforce = dec && dec.mode === 'enforce';
  if (enforce && !dec.approve) return skipOnce(w, coin, 'Decision layer rejected', `score ${dec.score}/10${dec.veto.length ? '; ' + dec.veto.join('; ') : ''}`);
  const nn = enforce ? Math.min(n, Math.max(1, Math.round(n * dec.mult))) : n;
  const r = acct.open(name, sd, nn, px, now);
  if (!r) return skipOnce(w, coin, 'Rejected: not enough margin', `${nn} ${name} contract(s)`);
  const notional = nn * contractUsd(name, r.fill);
  const p = { addr: w.addr, coin, name, sym: symOf(name), side, contracts: nn, entry: r.fill, mark: px,
              theirEntry: t.entry, theirAtEntry: hlMark, k: n / Math.abs(t.szi), theirPeak: Math.abs(t.szi), openTime: now, own: !!cfg.ownExits, joined: !!joining,
              adds: 0, trims: 0, realized: 0, openFees: r.fee, invested: notional, share,
              decision: dec ? { score: dec.score, approve: dec.approve, mult: dec.mult, mode: dec.mode, veto: dec.veto, f: dec.f } : null };
  st.open.push(p);
  delete st.skipSeen[w.addr + '|' + coin];
  const note = `${joining ? 'joined existing position' : 'new position'} (their entry ${t.entry}, ${(share * 100).toFixed(1)}% of their account)` +
               (nn < want ? `, sized ${want}→${nn} contracts (${n < want ? limitS(limit) : 'decision size'})` : '') +
               (held.length ? `, shares ${name} with ${held.map(p => nameOf(p.addr)).join(', ')}` : '') +
               (dec ? `, decision ${dec.score}/10 ${dec.approve ? 'approve' : 'reject'}${dec.mode === 'shadow' ? ' (shadow)' : ''}` : '');
  csv([iso(), side > 0 ? 'BUY' : 'SHORT', w.addr, nameOf(w.addr), p.sym, nn, r.fill.toPrecision(8), notional.toFixed(2), r.fee.toFixed(2), '', equity().toFixed(2), note]);
  log(`${side > 0 ? 'LONG' : 'SHORT'} ${nn} ${name} ($${notional.toFixed(0)}) @ ${r.fill.toPrecision(8)} copying ${nameOf(w.addr)} (${note})`);
  notify(`Paper ${side > 0 ? 'LONG' : 'SHORT'} ${nn} ${name}`,
    `Copying ${nameOf(w.addr)} (${note})\n$${notional.toFixed(0)} notional at ${r.fill.toPrecision(6)}\n${st.open.length} open, overnight margin ${(acct.requiredMargin(now, true) / equity() * 100).toFixed(0)}% of equity`, 'green_circle');
}

// close part of a copy; records the realized P&L and finishes the record when nothing is left.
// own = the bot's own decision (backstop, manual), not following the trader: the copy's target shrinks with it
function trim(p, n, note, action = 'TRIM', theirExit = null, { own = false, quiet = false } = {}) {
  const px = PRICES[p.name];
  if (!(px > 0)) { noteErr(`${action} of ${p.name} waiting on a price`); return false; }
  const r = acct.reduce(p.name, Math.min(n, p.contracts), px, Date.now(), action === 'TRIM' ? 'TRIM' : 'CLOSE');
  r.net = p.side * r.contracts * acct.specs[p.name].contract_size * (r.fill - p.entry) - r.fee; // this wallet's slice, at its own entry
  p.realized += r.net; p.mark = px; p.closeFees = (p.closeFees || 0) + r.fee;
  const before = p.contracts;
  p.contracts = Math.max(0, p.contracts - r.contracts);
  if (own && before) p.k *= p.contracts / before; // stay smaller instead of re-adding next loop
  if (!p.contracts) { finish(p, r.fill, note, theirExit, false); return true; }
  p.trims++;
  csv([iso(), 'TRIM', p.addr, nameOf(p.addr), p.sym, r.contracts, r.fill.toPrecision(8), (r.contracts * contractUsd(p.name, r.fill)).toFixed(2), r.fee.toFixed(2), r.net.toFixed(2), equity().toFixed(2), note]);
  log(`TRIM ${r.contracts} ${p.name} ${$(r.net, true)} (${note}), ${p.contracts} left`);
  if (!quiet) notify(`Paper TRIM ${p.sym} ${$(r.net, true)}`, `${nameOf(p.addr)}: ${note}\nClosed ${r.contracts} at ${r.fill.toPrecision(6)}, ${p.contracts} contract(s) left\n${pnlLine()}`, 'scissors');
  return true;
}
const closeAll = (p, note, theirExit) => trim(p, p.contracts, note, 'CLOSE', theirExit) || (p.pendingClose = { note, theirExit }, false);

function finish(p, exitPx, note, theirExit, liquidated) {
  st.open.splice(st.open.indexOf(p), 1);
  const total = p.realized - p.openFees;
  const rec = { ...p, contracts: 0, exit: exitPx, closeTime: Date.now(), pnl: total, ret: total / p.invested,
                theirRet: theirExit && p.theirEntry ? (theirExit / p.theirEntry - 1) * p.side : null, note };
  delete rec.pendingClose; delete rec.manual;
  st.closed.push(rec);
  if (liquidated) st.ignored[p.addr + '|' + p.coin] = true; // don't re-enter the same losing position
  const act = liquidated ? 'LIQUIDATED' : 'SELL';
  csv([iso(), act, p.addr, nameOf(p.addr), p.sym, '', exitPx.toPrecision(8), '', '', total.toFixed(2), equity().toFixed(2), note]);
  log(`${act} ${p.name} ${$(total, true)} (${(rec.ret * 100).toFixed(2)}% of notional) ${note}`);
  notify(`Paper ${act} ${p.sym} ${$(total, true)}`,
    `${nameOf(p.addr)}: ${note}\nYou ${(rec.ret * 100).toFixed(2)}% on notional after fees${rec.theirRet != null ? `, their price move ${(rec.theirRet * 100).toFixed(2)}%` : ''}\n${pnlLine()}`,
    liquidated ? 'rotating_light' : total >= 0 ? 'chart_with_upwards_trend' : 'chart_with_downwards_trend');
}

async function rebalance(w, p, t) {
  const their = Math.abs(t.szi);
  p.theirPeak = Math.max(p.theirPeak || 0, their);
  // Keep at least one contract while they still hold a real position: a profit-take that rounds our copy to 0 shouldn't
  // end the trade. Close only when they're under keepUntilPct (default 20%) of their peak size, or fully out.
  const keepPct = (cfg.keepUntilPct ?? 20) / 100;
  let target = Math.round(their * p.k);
  if (target <= 0 && their >= keepPct * p.theirPeak) target = 1;
  const diff = target - p.contracts;
  SKIP_SIDE = p.side;
  p.mark = PRICES[p.name] ?? p.mark;
  if (!diff) return;
  if (diff < 0) {
    if (target <= 0) { // they're down to a sliver; don't rebuy it until they fully close
      st.ignored[w.addr + '|' + p.coin] = true;
      return closeAll(p, `trader nearly closed (under ${Math.round(keepPct * 100)}% of their peak)`, t.value / their);
    }
    return trim(p, -diff, 'trader trimmed');
  }
  const px = PRICES[p.name], now = Date.now();
  let why = null, n = 0;
  if (cfg.skipAvgDown && t.upnl < 0) why = 'Add skipped (averaging down)';
  else if (!(px > 0)) why = 'Add skipped (no price)';
  else { const f = fitOvernight(p.name, sideS(p.side), diff, px, now, p.addr, p.joined); n = f.n;
         if (n < 1) why = `Add skipped (${limitS(f.limit)})`; }
  if (why) { p.k = p.contracts / their; return countSkip(w, p.coin, why); } // stay proportional from here on
  const r = acct.open(p.name, sideS(p.side), n, px, now);
  if (!r) { p.k = p.contracts / their; return countSkip(w, p.coin, 'Add skipped (margin rejected)'); }
  const notional = n * contractUsd(p.name, r.fill);
  p.entry = (p.entry * p.contracts + r.fill * n) / (p.contracts + n); p.contracts += n;
  p.adds++; p.openFees += r.fee; p.invested += notional;
  if (n < diff) p.k = p.contracts / their;
  csv([iso(), 'ADD', w.addr, nameOf(w.addr), p.sym, n, r.fill.toPrecision(8), notional.toFixed(2), r.fee.toFixed(2), '', equity().toFixed(2), 'trader added' + (n < diff ? ` (${diff}→${n}, overnight margin)` : '')]);
  log(`ADD ${n} ${p.name} ($${notional.toFixed(0)}) following ${nameOf(w.addr)}`);
  notify(`Paper ADD ${p.sym} +${n}`, `${nameOf(w.addr)} added to ${p.coin}\nAdded ${n} at ${r.fill.toPrecision(6)}, now ${p.contracts} contract(s)\n${pnlLine()}`, 'heavy_plus_sign');
}

// liquidations made by the engine on a price update
function onLiquidations(events) {
  for (const ev of events) {
    const slices = st.open.filter(x => x.name === ev.name), tot = slices.reduce((a, x) => a + x.contracts, 0) || 1, cs = acct.specs[ev.name].contract_size;
    for (const p of slices) {
      const fee = ev.fee * p.contracts / tot;
      p.realized += p.side * p.contracts * cs * (ev.fill - p.entry) - fee; p.closeFees = (p.closeFees || 0) + fee; p.contracts = 0;
      finish(p, ev.fill, ev.reason, null, true);
    }
  }
}

// From trimAt (15:55 ET) until 16:00 on weekdays: cut contracts, largest losers first, until overnight margin fits
function overnightBackstop(now) {
  const { weekday, min } = etParts(now), [h, m] = String(cfg.trimAt).split(':').map(Number);
  if (weekday === 'Sat' || weekday === 'Sun' || min < h * 60 + (m || 0) || min >= SIM.intradayEnd) return;
  const buf = (cfg.overnightBufferPct ?? 90) / 100;
  const cut = {}, before = equity();
  while (st.open.length && acct.requiredMargin(now, true) > buf * equity()) {
    const p = st.open.filter(x => x.contracts > 0 && acct.positions[x.name]).sort((a, b) => sliceUnreal(a) - sliceUnreal(b))[0];
    if (!p || !trim(p, 1, 'overnight margin trim (before 16:00 ET)', 'TRIM', null, { own: true, quiet: true })) break;
    cut[p.name] = (cut[p.name] || 0) + 1;
  }
  const n = Object.values(cut).reduce((a, b) => a + b, 0);
  if (!n) return;
  const msg = `Trimmed ${Object.entries(cut).map(([k, v]) => `${v} ${k}`).join(', ')} (${$(equity() - before, true)} incl. fees). Overnight margin now ${(acct.requiredMargin(now, true) / equity() * 100).toFixed(0)}% of equity.`;
  log('Overnight backstop: ' + msg);
  notify('Paper overnight trim', msg + '\n' + pnlLine(), 'scissors');
}

function recordFunding() { // move new funding settlements from the engine log into trades.csv
  for (const e of acct.log) {
    if (e[1] !== 'FUNDING' || e[0] <= (st.fundingAt || 0)) continue;
    st.fundingAt = e[0]; st.fundingPaid -= e[2];
    csv([iso(e[0]), 'FUNDING', '', '', '', '', '', '', '', e[2].toFixed(4), equity().toFixed(2), 'funding settled']);
  }
}

function recordEquity() { // account P&L sample: every 5 min, or sooner when it moves $1+
  const pnl = +(equity() - st.bankroll).toFixed(2), last = st.eqHist[st.eqHist.length - 1];
  if (!last || Date.now() - last[0] >= 300000 || Math.abs(pnl - last[1]) >= 1) st.eqHist.push([Date.now(), pnl]);
  if (st.eqHist.length > 20000) st.eqHist.splice(0, st.eqHist.length - 20000);
  const req = acct.requiredMargin(Date.now());
  if (req > 0) { const c = equity() / req; if (st.lowCushion == null || c < st.lowCushion) { st.lowCushion = c; st.lowCushionAt = Date.now(); } }
}

// Rick v2 exit: every position closes maxHoldHours after entry, whatever the trader does.
// (In the Jun–Nov tests a 3-day exit did as well as following the trader lately; stops, targets and trailing stops did worse.)
function ownExits(now) {
  for (const p of [...st.open]) {
    if (!p.own || p.pendingClose || p.manual) continue;
    const hrs = p.signal ? +((cfg.ownSignals || {}).holdHours) || 72 : +((cfg.ownExits || {}).maxHoldHours) || 72;
    if (now - p.openTime < hrs * 36e5) continue;
    if (!p.signal) st.ignored[p.addr + '|' + p.coin] = true;   // don't re-copy the same trader position after our exit
    closeAll(p, `Rick: ${hrs % 24 ? hrs + 'h' : hrs / 24 + '-day'} exit`, null);
  }
}

// Coinbase coin contracts as Hyperliquid coin names (index and gold contracts left out)
const NOT_COINS = new Set(['AI', 'CHINA', 'DFNSE', 'TECH', 'US 500', 'PAXG']);
const hlCoins = () => Object.keys(acct.specs).map(symOf).filter(s => !NOT_COINS.has(s))
  .map(s => ({ ZCASH: 'ZEC' })[s] || s.replace(/^1000/, 'k'));

// Rick's own trade ideas (signals.mjs): long after a down-flush, long when funding is very negative.
// Small fixed size, own 72h exit, never stacked on a contract that a copy already holds. Tracked apart from copies.
async function ownIdeas(now) {
  const o = cfg.ownSignals; if (!o || o.enabled === false) return;
  // Written rule (RULES.md): the lane switches itself off once it has lost killLossPct of the starting account.
  if (!st.sigKilled) {
    const lane = st.closed.filter(p => p.signal).reduce((a, p) => a + p.pnl, 0) + st.open.filter(p => p.signal).reduce((a, p) => a + posPnl(p), 0);
    const limit = -(o.killLossPct ?? 5) / 100 * st.bankroll;
    if (lane <= limit) { st.sigKilled = { at: now, pnl: lane };
      log(`Rick signals OFF: lane P&L $${lane.toFixed(0)} reached the written limit of $${limit.toFixed(0)}`);
      notify('Rick signals switched off', `The lane lost $${Math.abs(lane).toFixed(0)}, past its written limit. Open signal trades still close on their timer.`, 'octagonal_sign'); }
  }
  if (st.sigKilled) return;
  const cool = (o.cooldownHours ?? 72) * 36e5;
  st.sigLast ||= {}; st.sigSkip ||= {};
  for (const idea of SIG.ideas(hlCoins(), now)) {
    const { coin } = idea, name = cbName(coin);
    if (!name || !(PRICES[name] > 0) || (cfg.protected || []).includes(symOf(name))) continue;
    if (now - (st.sigLast[coin] || 0) < cool || now - (st.sigSkip[coin] || 0) < 6 * 36e5) continue;
    SKIP_SIDE = 1;
    const skip = (why, detail) => { st.sigSkip[coin] = now; countSkip(SIGW, coin, why, `${idea.kind}: ${detail}`); };
    if (st.open.some(p => p.name === name && p.contracts > 0)) { skip('Contract already held', 'a copy holds this contract'); continue; }
    if (st.open.filter(p => p.addr === SIGW.addr).length >= (o.maxOpen ?? 5)) { skip('Rick signal slots full', `${o.maxOpen ?? 5} own ideas already open`); continue; }
    if (new Set(st.open.map(p => p.name)).size >= cfg.maxOpen) { skip('Max open positions', `maxOpen ${cfg.maxOpen}`); continue; }
    const px = PRICES[name], per = contractUsd(name, px), targetUsd = (o.sizePct ?? 3) / 100 * equity(), want = Math.round(targetUsd / per);
    if (want < 1) { skip('Under one contract', `${o.sizePct ?? 3}% of equity = $${targetUsd.toFixed(0)}, one ${name} contract is $${per.toFixed(0)}`); continue; }
    const { n } = fitOvernight(name, 'long', want, px, now, SIGW.addr, false);
    if (n < 1) { skip('Won’t fit overnight margin', `${want} contract(s)`); continue; }
    let dec = null;
    try { dec = await DEC.decide({ cfg, w: SIGW, coin, side: 1, name, st, equity: equity(), notional: sliceNotional }); }
    catch (e) { noteErr('Decision layer: ' + e.message); }
    const r = acct.open(name, 'long', n, px, now);
    if (!r) { skip('Rejected: not enough margin', `${n} ${name} contract(s)`); continue; }
    const notional = n * contractUsd(name, r.fill);
    st.open.push({ addr: SIGW.addr, coin, name, sym: symOf(name), side: 1, contracts: n, entry: r.fill, mark: px,
      theirEntry: null, theirAtEntry: null, k: 0, theirPeak: 0, openTime: now, own: true, signal: idea.kind, joined: false,
      adds: 0, trims: 0, realized: 0, openFees: r.fee, invested: notional, share: null,
      decision: dec ? { score: dec.score, approve: dec.approve, mult: dec.mult, mode: dec.mode, veto: dec.veto, f: dec.f } : null });
    st.sigLast[coin] = now;
    const note = `Rick signal: ${idea.kind} (${idea.detail})`;
    csv([iso(), 'BUY', SIGW.addr, SIGW.label, symOf(name), n, r.fill.toPrecision(8), notional.toFixed(2), r.fee.toFixed(2), '', equity().toFixed(2), note]);
    log(`LONG ${n} ${name} ($${notional.toFixed(0)}) @ ${r.fill.toPrecision(8)} ${note}`);
    notify(`Paper LONG ${n} ${name} (Rick signal)`, `${note}\n$${notional.toFixed(0)} notional at ${r.fill.toPrecision(6)}`, 'bulb');
  }
}

function runManual() {
  for (const p of [...st.open]) {
    if (p.manual === 'half') { const n = Math.floor(p.contracts / 2); if (n >= 1 && trim(p, n, 'manual sell half', 'TRIM', null, { own: true })) delete p.manual; else delete p.manual; }
    else if (p.manual === 'all') { delete p.manual; st.ignored[p.addr + '|' + p.coin] = true; closeAll(p, 'manual sell', +MIDS[p.coin] || null); }
  }
}

let MIDS = {};
// Size copies against the trader's whole Hyperliquid account (perps + spot), refreshed hourly: many traders keep most
// of their money in spot and trade perps from it, so a share of the perps account alone overstates their bets.
// Per wallet or globally: "sizeBy": "perps" restores the old behaviour.
async function sizeBasis(w, perpsAv) {
  if ((w.sizeBy ?? cfg.sizeBy ?? 'total') === 'perps') return perpsAv;
  st.totalAv ||= {};
  const c = st.totalAv[w.addr];
  if (!c || Date.now() - c.at > 36e5) {
    try { const p = await hl({ type: 'portfolio', user: w.addr });
      const h = ((p || []).find(x => x[0] === 'day') || (p || []).find(x => x[0] === 'allTime') || [])[1];
      const v = +((h && h.accountValueHistory || []).at(-1) || [])[1];
      if (!(v > 0)) throw new Error('no account value');
      st.totalAv[w.addr] = { v, at: Date.now() };
    } catch (e) { if (!c) return perpsAv; c.at = Date.now() - 36e5 + 6e5; } // retry in 10 min, keep last value
  }
  return Math.max(perpsAv, st.totalAv[w.addr].v);
}
async function syncWallet(w) {
  const chs = await hl({ type: 'clearinghouseState', user: w.addr });
  const av = +(chs && chs.marginSummary && chs.marginSummary.accountValue) || 0;
  const basis = await sizeBasis(w, av);
  const theirs = new Map();
  for (const a of (chs.assetPositions || [])) {
    const q = a.position;
    theirs.set(q.coin, { szi: +q.szi, entry: +q.entryPx, value: Math.abs(+q.positionValue), upnl: +q.unrealizedPnl });
  }
  DEC.observe(w.addr, theirs);
  const first = !st.seen[w.addr];
  if (first) log(`Watching ${nameOf(w.addr)}: ${theirs.size} open positions${cfg.joinExisting ? ', joining eligible ones' : ', treated as history'}`);
  for (const p of st.open.filter(p => p.addr === w.addr && !p.pendingClose && !p.manual)) {
    if (p.own) continue;   // Rick v2 manages its own exits; the trader's closes, trims and adds are ignored
    const t = theirs.get(p.coin);
    if (!t || sgn(t.szi) !== p.side) closeAll(p, t ? (sgn(t.szi) < 0 ? 'trader flipped short' : 'trader flipped long') : 'trader closed', +MIDS[p.coin] || null);
    else await rebalance(w, p, t);
  }
  if (first) for (const coin of theirs.keys()) st.existing[w.addr + '|' + coin] = true;
  for (const [coin, t] of theirs) {
    const key = w.addr + '|' + coin;
    if (st.open.some(p => p.addr === w.addr && p.coin === coin)) continue;
    if (first && !cfg.joinExisting) st.ignored[key] = true;
    if (st.ignored[key]) continue;
    const cH = confirmHoursOf(cfg, w);
    let fresh = false; // a trade that just finished its wait: enter at today's price, as backtested
    if (cH > 0) {
      const h = await HOLD.held(w.addr, coin, sgn(t.szi));
      if (h < cH) { if (!st.waitLogged?.[key]) { (st.waitLogged ||= {})[key] = 1; log('waiting', nameOf(w.addr), coin, `held ${h.toFixed(1)}h of ${cH}h before copying`); } continue; }
      fresh = h < cH + 2; // positions held longer (e.g. already open when the bot started) keep the normal price band
    }
    await enter(w, coin, t, basis, first || !!st.existing[key], fresh);
  }
  for (const k of [...Object.keys(st.skipSeen), ...Object.keys(st.ignored), ...Object.keys(st.existing), ...Object.keys(st.decided || {})]) {
    const [a, c] = k.split('|');
    if (a === w.addr && !theirs.has(c)) { delete st.skipSeen[k]; delete st.ignored[k]; delete st.existing[k]; if (st.decided) delete st.decided[k]; }
  }
  HOLD.forget(w.addr, theirs);
  for (const k of Object.keys(st.waitLogged || {})) { const [a, c] = k.split('|'); if (a === w.addr && !theirs.has(c)) delete st.waitLogged[k]; }
  st.seen[w.addr] = true;
}

// ---------- main loop ----------
let running = true, wake = null;
async function loop() {
  while (running) {
    const started = Date.now();
    try { cfg = loadCfg(); } catch (e) { noteErr('config.json unreadable, keeping previous: ' + e.message); }
    let fresh = false;
    try { // one call returns specs, funding rates and index prices
      const { specs, prices } = await fetchProducts(cfg.productsUrl || undefined);
      if (!Object.keys(specs).length) throw new Error('no PERP contracts in the response');
      acct.specs = { ...acct.specs, ...specs }; PRICES = prices; fresh = true;
      st.cbCoins = Object.keys(specs).sort(); st.cbAt = Date.now();
    } catch (e) { noteErr('Coinbase specs/prices: ' + e.message); }
    try { MIDS = await hl({ type: 'allMids' }); } catch (e) { noteErr('Hyperliquid prices: ' + e.message); }
    if (fresh) {
      const now = Date.now();
      onLiquidations(acct.onPrice(PRICES, now));
      recordFunding();
      for (const p of st.open) p.mark = PRICES[p.name] ?? p.mark;
      runManual();
      ownExits(now);
      overnightBackstop(now);
      try { await SIG.tick(hlCoins()); } catch (e) { noteErr('Signals: ' + e.message); }
      for (const w of cfg.wallets) {
        try { await syncWallet(w); }
        catch (e) { noteErr(`${nameOf(w.addr)}: ${e.message}`); if (e.rateLimited) { log('Rate limited: pausing 60s'); await sleep(60000); break; } }
        await sleep(300);
      }
      try { await ownIdeas(now); } catch (e) { noteErr('Own ideas: ' + e.message); }
      try { await CTL.tick(st, { coins: hlCoins(), now, holdHours: +((cfg.ownExits || {}).maxHoldHours) || 72 }); } catch (e) { noteErr('Controls: ' + e.message); }
      const watched = new Set(cfg.wallets.map(w => w.addr));
      for (const p of [...st.open]) {
        if (p.pendingClose) { const pc = p.pendingClose; delete p.pendingClose; closeAll(p, pc.note, pc.theirExit); }
        else if (!watched.has(p.addr) && !p.own) closeAll(p, 'wallet removed from watchlist', null);
      }
    }
    st.lastLoop = Date.now();
    recordEquity();
    save();
    const wait = cfg.intervalSec * 1000 - (Date.now() - started);
    if (wait > 0) await new Promise(r => { wake = r; setTimeout(r, wait); });
    wake = null;
  }
}

// ---------- dashboard ----------
const esc = s => String(s ?? '').replace(/[&<>"]/g, c => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;' }[c]));
const pctS = x => x == null || !isFinite(x) ? '–' : (x * 100).toFixed(2) + '%';
const heldS = ms => { if (ms == null || !isFinite(ms) || ms < 0) return '–'; const m = Math.round(ms / 6e4);
  if (m < 60) return m + 'm'; const h = ms / 36e5; if (h < 24) return h.toFixed(1) + 'h';
  const d = Math.floor(h / 24); return d + 'd ' + Math.round(h - d * 24) + 'h'; };
const TOKEN = crypto.randomBytes(16).toString('hex');
function sellCell(p, v) {
  if (p.manual || p.pendingClose) return '<span class="m">Selling…</span>';
  const id = esc(p.addr + '|' + p.coin), f = (what, label, q) => `<form method="post" action="/sell" style="display:inline" onsubmit="return confirm('${q}')"><input type="hidden" name="id" value="${id}"><input type="hidden" name="what" value="${what}"><input type="hidden" name="t" value="${TOKEN}"><button class="b">${label}</button></form>`;
  return (p.contracts >= 2 ? f('half', 'Half', `Close half of ${esc(p.name)} now? (P&L so far ${$(v, true)})`) + ' ' : '') +
         f('all', 'All', `Close all ${esc(p.name)} now? (P&L ${$(v, true)}) The bot won’t reopen it until the trader opens a new position.`);
}
const CHART_JS = `(function(){
var D=JSON.parse(document.getElementById('chartdata').textContent);
var P={'24h':864e5,'7d':6048e5,'30d':2592e6,'All':Infinity}, cur=decodeURIComponent(location.hash.slice(1))||'7d'; if(!P[cur]) cur='7d';
var box=document.getElementById('chart'), tabs=document.getElementById('ptabs'), sum=document.getElementById('psum');
function money(n,s){return (n<0?'−':s&&n>0?'+':'')+'$'+Math.abs(n).toFixed(2);}
function when(t,long){var d=new Date(t);return long?d.toLocaleString([], {month:'short',day:'numeric',hour:'numeric',minute:'2-digit'}):d.toLocaleDateString([], {month:'short',day:'numeric'});}
function windowed(series,from,now,endVal){var before=null,out=[];for(var i=0;i<series.length;i++){if(series[i][0]<from)before=series[i];else out.push(series[i]);}
  if(before)out.unshift([from,before[1]]);else if(!out.length||out[0][0]>from)out.unshift([Math.max(from,D.start),out.length?out[0][1]:0]);out.push([now,endVal]);return out;}
function draw(){
  tabs.innerHTML=Object.keys(P).map(function(k){return '<button class="b'+(k===cur?' on':'')+'" data-p="'+k+'">'+k+'</button>';}).join(' ');
  var now=Date.now(), from=P[cur]===Infinity?D.start:Math.max(D.start,now-P[cur]);
  var eq=windowed(D.eq,from,now,D.now);
  var cum=0,rz=[[D.start,0]];D.closed.forEach(function(c){cum+=c[1];rz.push([c[0],cum]);});var rzw=windowed(rz,from,now,cum);
  var chg=eq[eq.length-1][1]-eq[0][1], rchg=rzw[rzw.length-1][1]-rzw[0][1];
  sum.innerHTML='Account P&amp;L over '+(cur==='All'?'all time':'the last '+cur)+': <b class="'+(chg>0?'pos':chg<0?'neg':'')+'">'+money(chg,1)+'</b> &nbsp;·&nbsp; realized: <b class="'+(rchg>0?'pos':rchg<0?'neg':'')+'">'+money(rchg,1)+'</b>'+(D.eq.length<3?' <span class="m">(account line started recording '+when(D.eq.length?D.eq[0][0]:now,1)+')</span>':'');
  var W=900,H=260,L=64,R=14,T=14,B=30, all=eq.concat(rzw), ys=all.map(function(p){return p[1];}).concat([0]);
  var lo=Math.min.apply(null,ys),hi=Math.max.apply(null,ys); if(hi-lo<1){hi+=0.5;lo-=0.5;} var pad=(hi-lo)*0.08; hi+=pad; lo-=pad;
  var t0=from,t1=now; if(t1-t0<6e4)t0=t1-6e4;
  function x(t){return L+(t-t0)/(t1-t0)*(W-L-R);} function y(v){return T+(hi-v)/(hi-lo)*(H-T-B);}
  function path(s,step){var d='';for(var i=0;i<s.length;i++){var X=x(s[i][0]).toFixed(1),Y=y(s[i][1]).toFixed(1);if(!i)d+='M'+X+' '+Y;else d+=(step?'H'+X+'V'+Y:'L'+X+' '+Y);}return d;}
  var g='';for(var k=0;k<=4;k++){var v=lo+(hi-lo)*k/4,Y=y(v).toFixed(1);g+='<line x1="'+L+'" x2="'+(W-R)+'" y1="'+Y+'" y2="'+Y+'" stroke="var(--line)"/><text x="'+(L-8)+'" y="'+Y+'" dy="4" text-anchor="end" font-size="12" fill="var(--m)">'+money(v)+'</text>';}
  g+='<line x1="'+L+'" x2="'+(W-R)+'" y1="'+y(0).toFixed(1)+'" y2="'+y(0).toFixed(1)+'" stroke="var(--m)" stroke-dasharray="4 4"/>';
  g+='<text x="'+L+'" y="'+(H-8)+'" font-size="12" fill="var(--m)">'+when(t0,P[cur]<=864e5)+'</text><text x="'+(W-R)+'" y="'+(H-8)+'" text-anchor="end" font-size="12" fill="var(--m)">Now</text>';
  var col=chg>=0?'var(--p)':'var(--n)';
  box.innerHTML='<svg viewBox="0 0 '+W+' '+H+'" width="100%" role="img" aria-label="Profit and loss chart">'+g+
    '<path d="'+path(rzw,1)+'" fill="none" stroke="var(--m)" stroke-width="1.5" stroke-dasharray="5 4"/>'+
    '<path d="'+path(eq,0)+'" fill="none" stroke="'+col+'" stroke-width="2.25" stroke-linejoin="round"/>'+
    '<line id="hx" y1="'+T+'" y2="'+(H-B)+'" stroke="var(--m)" visibility="hidden"/><circle id="hd" r="4" fill="'+col+'" visibility="hidden"/>'+
    '<rect id="hit" x="'+L+'" y="'+T+'" width="'+(W-L-R)+'" height="'+(H-T-B)+'" fill="transparent"/></svg>'+
    '<div class="legend"><span><i style="background:'+col+'"></i>Account P&amp;L (incl. open positions)</span><span><i class="dash"></i>Realized P&amp;L (closed trades)</span></div><div id="tip" class="m"> </div>';
  var svg=box.querySelector('svg'),hit=svg.getElementById('hit'),hx=svg.getElementById('hx'),hd=svg.getElementById('hd'),tip=document.getElementById('tip');
  hit.addEventListener('mousemove',function(e){var r=svg.getBoundingClientRect(),t=t0+((e.clientX-r.left)/r.width*W-L)/(W-L-R)*(t1-t0),best=eq[0];
    eq.forEach(function(p){if(Math.abs(p[0]-t)<Math.abs(best[0]-t))best=p;});var X=x(best[0]),Y=y(best[1]);
    hx.setAttribute('x1',X);hx.setAttribute('x2',X);hx.setAttribute('visibility','visible');hd.setAttribute('cx',X);hd.setAttribute('cy',Y);hd.setAttribute('visibility','visible');
    tip.innerHTML=when(best[0],1)+': account P&amp;L <b>'+money(best[1],1)+'</b>';});
  hit.addEventListener('mouseleave',function(){hx.setAttribute('visibility','hidden');hd.setAttribute('visibility','hidden');tip.innerHTML='&nbsp;';});
}
tabs.addEventListener('click',function(e){var b=e.target.closest('[data-p]');if(!b)return;cur=b.getAttribute('data-p');history.replaceState(null,'','/#'+cur);draw();});
draw();
setTimeout(function(){location.replace('/#'+cur);location.reload();},30000);
})();`;
function chartHtml() {
  const data = { start: st.startedAt, now: +(equity() - st.bankroll).toFixed(2), eq: st.eqHist,
                 closed: st.closed.filter(p => p.closeTime).map(p => [p.closeTime, +(+p.pnl || 0).toFixed(2)]).sort((a, b) => a[0] - b[0]) };
  return `<h2>Profit and loss</h2><div id="ptabs"></div><p id="psum" class="m" style="margin:8px 0 6px"></p><div id="chart" class="chartbox"></div>
<script type="application/json" id="chartdata">${JSON.stringify(data)}</script><script>${CHART_JS}</script>`;
}
function page(msg) {
  const now = Date.now(), eq = equity(), pnl = eq - st.bankroll, c = n => n > 0 ? 'pos' : n < 0 ? 'neg' : '';
  const intra = isIntraday(now), reqNow = acct.requiredMargin(now), reqOn = acct.requiredMargin(now, true);
  const wins = st.closed.filter(p => p.pnl > 0).length;
  const rows = (arr, f, n) => arr.length ? arr.map(f).join('') : `<tr><td colspan="${n}" class="m">None yet</td></tr>`;
  const byW = {};
  for (const p of st.closed) { const b = byW[p.addr] ||= { label: nameOf(p.addr), n: 0, pnl: 0, wins: 0, open: 0 }; b.n++; b.pnl += p.pnl; if (p.pnl > 0) b.wins++; }
  for (const p of st.open) { const b = byW[p.addr] ||= { label: nameOf(p.addr), n: 0, pnl: 0, wins: 0, open: 0 }; b.open += posPnl(p); }
  const dpx = x => x == null ? '–' : +(+x).toPrecision(6);
  const decB = p => p.decision && p.decision.score != null ? ` <span class="${p.decision.approve ? 'pos' : 'neg'}" title="${esc((p.decision.veto || []).join('; '))}">${p.decision.score}${p.decision.approve ? '✓' : '✗'}</span>` : '';
  const decSum = () => { const g = { yes: { n: 0, pnl: 0, w: 0 }, no: { n: 0, pnl: 0, w: 0 } };
    for (const p of st.closed.filter(x => x.decision && x.decision.score != null)) { const b = g[p.decision.approve ? 'yes' : 'no']; b.n++; b.pnl += p.pnl; if (p.pnl > 0) b.w++; }
    const open = { yes: 0, no: 0 }; for (const p of st.open.filter(x => x.decision && x.decision.score != null)) open[p.decision.approve ? 'yes' : 'no'] += posPnl(p);
    const cell = (k, label) => `<td>${label}</td><td class="r">${g[k].n}</td><td class="r">${g[k].n ? Math.round(g[k].w / g[k].n * 100) + '%' : '–'}</td><td class="r ${c(g[k].pnl)}">${$(g[k].pnl, true)}</td><td class="r ${c(open[k])}">${$(open[k], true)}</td>`;
    const mode = ((cfg.decide || {}).mode) || 'shadow';
    return `<h2>Decision layer <span class="m" style="font-size:14px;font-weight:400">(${esc(mode)}${mode === 'shadow' ? ': scores every copy, trades all of them' : ''}; min score ${((cfg.decide || {}).minScore) ?? 5}/10)</span></h2>
<div class="sc"><table><tr><th>Would have</th><th class="r">Closed</th><th class="r">Winners</th><th class="r">Closed P&amp;L</th><th class="r">Open P&amp;L</th></tr><tr>${cell('yes', 'Approved')}</tr><tr>${cell('no', 'Rejected')}</tr></table></div>
<div class="sc"><table><tr><th>Source</th><th class="r">Closed</th><th class="r">Winners</th><th class="r">Closed P&amp;L</th><th class="r">Open</th><th class="r">Open P&amp;L</th></tr>${[['Copies', p => !p.signal], ['Rick signal: down-flush', p => p.signal === 'down-flush'], ['Rick signal: funding very negative', p => p.signal === 'funding very negative']].map(([lab, f]) => { const cl = st.closed.filter(f), op = st.open.filter(f), pn = cl.reduce((a, p) => a + p.pnl, 0), up = op.reduce((a, p) => a + posPnl(p), 0);
      return `<tr><td>${lab}</td><td class="r">${cl.length}</td><td class="r">${cl.length ? Math.round(cl.filter(p => p.pnl > 0).length / cl.length * 100) + '%' : '–'}</td><td class="r ${c(pn)}">${$(pn, true)}</td><td class="r">${op.length}</td><td class="r ${c(up)}">${$(up, true)}</td></tr>`; }).join('')}</table></div>
<p class="m">${cfg.ownSignals && cfg.ownSignals.enabled !== false ? `Rick’s own ideas are on: long after a down-flush or when funding is very negative, ${cfg.ownSignals.sizePct ?? 3}% of equity each, up to ${cfg.ownSignals.maxOpen ?? 5} open.` : 'Rick’s own ideas are off.'}${cfg.skipCrowdedSide ? ' Copies on the crowded side (by funding) are skipped.' : ''}</p>
<p class="m">Score per copy is shown next to the contract (✓ approve, ✗ reject; hover for vetoes). Details: decisions.csv · node decide-report.mjs</p>`; };
  return `<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>RICKS Perps Paper Bot ${$(pnl, true)} (${(pnl / st.bankroll * 100 >= 0 ? '+' : '') + (pnl / st.bankroll * 100).toFixed(2) + '%'})</title><style>
:root{--bg:#eef2f6;--card:#fff;--line:#d5dde7;--t:#152131;--m:#5b6b7e;--p:#13866f;--n:#c23a52}
@media(prefers-color-scheme:dark){:root{--bg:#0e1622;--card:#16212f;--line:#26344a;--t:#dfe7f1;--m:#8497ad;--p:#35b39a;--n:#e35d74}}
body{margin:0;background:var(--bg);color:var(--t);font:15px/1.5 system-ui,sans-serif;font-variant-numeric:tabular-nums}
.w{max-width:1100px;margin:0 auto;padding:20px 16px}h1{margin:0 0 4px;font-size:26px}h2{font-size:18px;margin:24px 0 8px}
.m{color:var(--m)}.pos{color:var(--p)}.neg{color:var(--n)}
.figs{display:grid;grid-template-columns:repeat(auto-fit,minmax(150px,1fr));gap:10px;margin-top:14px}
.f{background:var(--card);border:1px solid var(--line);border-radius:8px;padding:12px}.f b{display:block;font-size:24px}
.sc{overflow-x:auto}table{border-collapse:collapse;width:100%;font-size:14px;background:var(--card)}
th,td{text-align:left;padding:6px 10px;border-bottom:1px solid var(--line);white-space:nowrap}th{color:var(--m);font-weight:500}.r{text-align:right}
.b{font:inherit;font-size:13px;font-weight:600;padding:3px 10px;border-radius:6px;border:1px solid var(--line);background:transparent;color:var(--t);cursor:pointer}.b:hover{border-color:var(--n);color:var(--n)}
.b.on{background:var(--t);color:var(--bg);border-color:var(--t)}
.chartbox{background:var(--card);border:1px solid var(--line);border-radius:8px;padding:10px 12px 6px}
.legend{display:flex;gap:18px;flex-wrap:wrap;font-size:13px;color:var(--m);margin-top:4px}.legend i{display:inline-block;width:18px;height:3px;border-radius:2px;vertical-align:middle;margin-right:6px}.legend i.dash{background:repeating-linear-gradient(90deg,var(--m) 0 5px,transparent 5px 9px)}
#tip{font-size:13px;min-height:1.4em;margin-top:2px}
.msg{background:var(--card);border:1px solid var(--line);border-left:4px solid var(--p);border-radius:6px;padding:8px 12px;margin:14px 0 0}
</style></head><body><div class="w"><h1>RICKS Perps Paper Bot</h1>
<p class="msg"><b>Coinbase US perps rules.</b> Whole contracts, cross margin, intraday margin ${String(Math.floor(SIM.intradayStart / 60)).padStart(2, '0')}:${String(SIM.intradayStart % 60).padStart(2, '0')}–${SIM.intradayEnd / 60}:00 ET on weekdays, overnight margin otherwise (now: <b>${intra ? 'intraday' : 'overnight'}</b>). Each copy is the trader’s position as a share of their ${(cfg.sizeBy ?? 'total') === 'perps' ? 'perps account' : 'whole account (perps + spot, refreshed hourly)'} × your equity${cfg.sizeScale !== 1 ? ` × ${cfg.sizeScale}` : ''}, rounded to contracts and kept within overnight margin. Positions a trader already held when first watched (joins) may use at most ${cfg.maxJoinPct}% of that margin, keeping the rest for new trades; each wallet gets its share (default ${cfg.maxPerTraderPct}%) of each pool. From ${esc(cfg.trimAt)} ET contracts are trimmed until overnight margin is under ${cfg.overnightBufferPct}% of equity. $${SIM.feePerContract.toFixed(2)} per contract per side, ${SIM.slippageBps} bps slippage, hourly funding. ${cfg.stackCopies === false ? 'One copy per contract.' : 'Wallets on the same side of a contract share one position, each wallet’s part tracked separately; opposite sides can’t both be held.'}</p>
<p class="m">${cfg.joinExisting ? 'Joins positions they already hold' : 'Copies new positions only'}${confirmHoursOf(cfg, {}) > 0 ? ` after they’ve held ${confirmHoursOf(cfg, {})}h` : ''}${cfg.maxChasePct != null ? ` unless price ran more than ${cfg.maxChasePct}% past their entry` : ''}${cfg.maxDipPct != null ? ` or sits more than ${cfg.maxDipPct}% against it` : ''}${cfg.maxLeaderSharePct > 0 ? `; skips bets over ${cfg.maxLeaderSharePct}% of the trader’s account` : ''}; ${cfg.ownExits ? `<b>own exits</b>: closes ${(+cfg.ownExits.maxHoldHours || 72)}h after entry and ignores the trader’s closes, trims and adds` : `follows adds and trims${cfg.skipAvgDown ? ', skips adds while they’re losing' : ''}`}; ${cfg.maxOpen} open max. Started ${iso(st.startedAt).slice(0, 10)}, last check ${Math.round((now - st.lastLoop) / 1000)}s ago, ${cfg.wallets.length} wallets. No real orders are placed.</p>
<div class="figs"><div class="f"><b class="${c(pnl)}">${$(pnl, true)} <span style="font-size:15px">(${(pnl / st.bankroll * 100 >= 0 ? '+' : '') + (pnl / st.bankroll * 100).toFixed(2) + '%'})</span></b><span class="m">Net P&amp;L on $${st.bankroll.toFixed(2)}</span></div>
<div class="f"><b>$${eq.toFixed(2)}</b><span class="m">Equity</span></div>
<div class="f"><b>${eq > 0 ? Math.round(reqNow / eq * 100) : 0}%</b><span class="m">Margin used now (${intra ? 'intraday' : 'overnight'})</span></div>
<div class="f"><b>${eq > 0 ? Math.round(reqOn / eq * 100) : 0}%</b><span class="m">Overnight margin need</span></div>
<div class="f"><b>${capacity() > 0 ? Math.round(marginWhere(p => p.joined) / capacity() * 100) : 0}% <span class="m" style="font-size:14px;display:inline">of ${cfg.maxJoinPct}%</span></b><span class="m">Join budget used</span></div>
<div class="f"><b>${$(-st.fundingPaid, true)}</b><span class="m">Funding settled</span></div>
<div class="f"><b>${st.closed.length ? Math.round(wins / st.closed.length * 100) + '%' : '–'}</b><span class="m">Winners, ${st.closed.length} closed</span></div></div>
${msg ? `<p class="msg">${esc(msg)}</p>` : ''}
${chartHtml()}
<h2>Open</h2><div class="sc"><table><tr><th>Contract</th><th>Copying</th><th class="r">Contracts</th><th class="r">Notional</th><th class="r">Held</th><th class="r">Your avg</th><th class="r">Now</th><th class="r">P&amp;L after fees</th><th class="r">P&amp;L %</th><th class="r">Adds / trims</th><th class="r">Close</th></tr>
${rows(st.open, p => { const v = posPnl(p); return `<tr><td><b>${esc(p.name)}</b> <span class="${p.side > 0 ? 'pos' : 'neg'}">${sideS(p.side)}</span>${p.joined ? ' <span class="m">joined</span>' : ''}${decB(p)}</td><td>${esc(nameOf(p.addr))}</td><td class="r">${p.contracts}</td><td class="r">$${p.contracts ? sliceNotional(p).toFixed(0) : '–'}</td><td class="r">${heldS(now - p.openTime)}</td><td class="r">${dpx(p.entry)}</td><td class="r">${dpx(p.mark)}</td><td class="r ${c(v)}">${$(v, true)}</td><td class="r ${c(v)}">${p.invested > 0 ? (v >= 0 ? '+' : '') + (v / p.invested * 100).toFixed(2) + '%' : '–'}</td><td class="r">${p.adds} / ${p.trims}</td><td class="r">${sellCell(p, v)}</td></tr>`; }, 11)}</table></div>
<h2>By wallet</h2><div class="sc"><table><tr><th>Wallet</th><th class="r">Share</th><th class="r">New trades: margin used</th><th class="r">Joins: margin used</th><th class="r">Closed</th><th class="r">Winners</th><th class="r">Closed P&amp;L</th><th class="r">Open P&amp;L</th></tr>
${rows(cfg.wallets.map(w => ({ w, b: byW[w.addr] || { label: nameOf(w.addr), n: 0, pnl: 0, wins: 0, open: 0 } })).concat(Object.entries(byW).filter(([a]) => !cfg.wallets.some(w => w.addr === a)).map(([a, b]) => ({ w: { addr: a }, b }))), ({ w, b }) => {
  const sh = walletShare(w.addr), cap = capacity(), nu = marginWhere(p => p.addr === w.addr && !p.joined), jo = marginWhere(p => p.addr === w.addr && p.joined);
  const pct = (u, pool) => pool > 0 ? `${Math.round(u / pool * 100)}% of ${Math.round(sh * 100)}%` : '–';
  return `<tr><td>${esc(b.label)}</td><td class="r">${Math.round(sh * 100)}%</td><td class="r">${pct(nu, cap)}</td><td class="r">${pct(jo, joinPool())}</td><td class="r">${b.n}</td><td class="r">${b.n ? Math.round(b.wins / b.n * 100) + '%' : '–'}</td><td class="r ${c(b.pnl)}">${$(b.pnl, true)}</td><td class="r ${c(b.open)}">${$(b.open, true)}</td></tr>`; }, 8)}</table></div>
<h2>Recent closed</h2><div class="sc"><table><tr><th>Closed</th><th>Contract</th><th>Copying</th><th class="r">Notional in</th><th class="r">Held</th><th class="r">P&amp;L</th><th class="r">Yours (on notional)</th><th class="r">Their price move</th><th>Why</th></tr>
${rows(st.closed.slice(-25).reverse(), p => `<tr><td>${iso(p.closeTime).slice(5, 16).replace('T', ' ')}</td><td><b>${esc(p.name)}</b> ${sideS(p.side)}${decB(p)}</td><td>${esc(nameOf(p.addr))}</td><td class="r">$${p.invested.toFixed(0)}</td><td class="r">${heldS(p.closeTime - p.openTime)}</td><td class="r ${c(p.pnl)}">${$(p.pnl, true)}</td><td class="r ${c(p.ret)}">${pctS(p.ret)}</td><td class="r">${pctS(p.theirRet)}</td><td class="m">${esc(p.note)}</td></tr>`, 9)}</table></div>
${CTL.html(CTL.summary(st, { btcNow: PRICES['BTC PERP'], equityNow: equity(), bankroll: st.bankroll, posPnl }))}
${decSum()}
<h2>Skipped signals</h2><p class="m">${Object.entries(st.skips).map(([k, v]) => `${esc(k)}: ${v}`).join(' · ') || 'None yet'}</p>
${st.errors.length ? `<h2>Recent errors</h2><p class="m">${st.errors.slice(0, 5).map(esc).join('<br>')}</p>` : ''}
<p class="m">Full log: trades.csv · Raw data: <a href="/state.json" style="color:inherit">/state.json</a></p></div></body></html>`;
}
http.createServer((req, res) => {
  if (req.method === 'POST' && req.url === '/sell') {
    let body = '';
    req.on('data', d => { body += d; if (body.length > 4096) req.destroy(); });
    req.on('end', () => {
      const f = new URLSearchParams(body), p = st.open.find(x => x.addr + '|' + x.coin === f.get('id'));
      let msg;
      if (f.get('t') !== TOKEN) msg = 'That page was out of date. Reload and try again.';
      else if (!p) msg = 'That position is already closed.';
      else if (!['half', 'all'].includes(f.get('what'))) msg = 'Unknown action.';
      else { p.manual = f.get('what'); save(); if (wake) wake(); msg = `Closing ${p.manual === 'all' ? 'all' : 'half'} of ${p.name}. Refresh in a few seconds.`; log(`Manual close queued: ${p.manual} ${p.name}`); }
      res.writeHead(303, { Location: '/?msg=' + encodeURIComponent(msg) }); res.end();
    });
    return;
  }
  if (req.url.startsWith('/state.json')) { res.setHeader('Content-Type', 'application/json'); res.end(JSON.stringify({ ...st, acct: acct.toJSON() })); return; }
  res.setHeader('Content-Type', 'text/html; charset=utf-8'); res.end(page(new URL(req.url, 'http://x').searchParams.get('msg')));
}).listen(cfg.port, process.env.BIND || cfg.host || '0.0.0.0', () => log(`Perps paper bot (Coinbase CDE rules) on http://localhost:${cfg.port}, ${cfg.wallets.length} wallets, $${st.bankroll} account`));

for (const sig of ['SIGINT', 'SIGTERM']) process.on(sig, () => { running = false; save(); log('Saved state, exiting'); process.exit(0); });
if (!cfg.wallets.length) log('WARNING: config.json has no wallets.');
notify('Perps paper bot started', `Coinbase CDE rules, ${cfg.wallets.length} wallets. ${pnlLine()}`, 'robot');
loop();
