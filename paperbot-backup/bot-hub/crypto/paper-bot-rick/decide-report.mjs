// decide-report.mjs: is the decision layer separating winners from losers?
//   node decide-report.mjs > decide-report.md
// Uses closed copies in state.json that carry a decision (and open ones at their current P&L, shown separately).
import fs from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';

const DIR = path.dirname(fileURLToPath(import.meta.url));
const st = JSON.parse(fs.readFileSync(path.join(DIR, 'state.json'), 'utf8'));
const cfg = JSON.parse(fs.readFileSync(path.join(DIR, 'config.json'), 'utf8'));
const names = Object.fromEntries((cfg.wallets || []).map(w => [w.addr.toLowerCase(), w.label]));
const C = st.closed.filter(p => p.decision && p.decision.score != null);
const $ = n => (n < 0 ? '-' : '+') + '$' + Math.abs(n).toFixed(2);
const pc = x => x == null || !isFinite(x) ? '–' : (x >= 0 ? '+' : '') + (x * 100).toFixed(2) + '%';
const med = a => { if (!a.length) return null; const s = [...a].sort((x, y) => x - y), m = s.length >> 1; return s.length % 2 ? s[m] : (s[m - 1] + s[m]) / 2; };

function row(label, xs) {
  if (!xs.length) return `| ${label} | 0 | – | – | – | – |`;
  const pnl = xs.reduce((a, p) => a + p.pnl, 0), w = xs.filter(p => p.pnl > 0).length;
  return `| ${label} | ${xs.length} | ${Math.round(w / xs.length * 100)}% | ${$(pnl)} | ${pc(xs.reduce((a, p) => a + p.ret, 0) / xs.length)} | ${pc(med(xs.map(p => p.ret)))} |`;
}
const head = '| | Closed | Winners | P&L | Avg per copy | Median |\n|---|---|---|---|---|---|';
const out = [];
out.push(`# Decision layer report`, ``,
  `Mode: **${(cfg.decide || {}).mode || 'shadow'}**, min score ${(cfg.decide || {}).minScore ?? 5}/10. ` +
  `${C.length} closed copies with a decision since ${new Date(st.startedAt).toISOString().slice(0, 10)}.`, ``);
if (C.length < 30) out.push(`> Only ${C.length} closed copies so far. Treat every split below as noise until there are 50+.`, ``);

out.push(`## Approved vs rejected`, head, row('Approved', C.filter(p => p.decision.approve)), row('Rejected', C.filter(p => !p.decision.approve)),
  row('Rejected by a veto', C.filter(p => p.decision.veto && p.decision.veto.length)), row('All', C), ``);

out.push(`## By score`, head);
for (const [lo, hi] of [[0, 4], [4, 5], [5, 6], [6, 7], [7, 8], [8, 10.01]])
  out.push(row(`${lo}–${hi > 10 ? 10 : hi}`, C.filter(p => p.decision.score >= lo && p.decision.score < hi)));
out.push('');

out.push(`## Each check on its own`, `A check that works should show passed > failed.`, ``, '| Check | Passed: n | Passed: avg | Failed: n | Failed: avg |', '|---|---|---|---|---|');
const avg = xs => xs.length ? pc(xs.reduce((a, p) => a + p.ret, 0) / xs.length) : '–';
for (const k of ['rank', 'btc', 'trend', 'chase', 'volume', 'funding', 'consensus']) {
  const has = C.filter(p => p.decision.f && p.decision.f[k] != null);
  const yes = has.filter(p => p.decision.f[k] >= 0.5), no = has.filter(p => p.decision.f[k] < 0.5);
  out.push(`| ${k} | ${yes.length} | ${avg(yes)} | ${no.length} | ${avg(no)} |`);
}
out.push('');

// news context (logged only): does any of it line up with results?
const N = C.filter(p => p.decision.f && p.decision.f.fng != null);
out.push(`## News context`, `Recorded on each trade by news.mjs. It does not affect trading. ${N.length} of ${C.length} closed copies have it.`, ``, head);
for (const [lo, hi, lab] of [[0, 25, 'Extreme fear (0–24)'], [25, 50, 'Fear (25–49)'], [50, 75, 'Greed (50–74)'], [75, 101, 'Extreme greed (75+)']])
  out.push(row('Fear & Greed: ' + lab, N.filter(p => p.decision.f.fng >= lo && p.decision.f.fng < hi)));
const NW = C.filter(p => p.decision.f && p.decision.f.newsWith != null);
out.push(row('Headlines agree with the trade', NW.filter(p => p.decision.f.newsWith > 0)), row('Headlines against the trade', NW.filter(p => p.decision.f.newsWith < 0)),
  row('No headlines or neutral', NW.filter(p => p.decision.f.newsWith === 0)), row('Coin had an event flag', NW.filter(p => p.decision.f.newsEvents)),
  row('Busy macro day (5+ macro headlines)', C.filter(p => p.decision.f && p.decision.f.macro24 >= 5)), '');
// Controls: random twins and skipped trades (controls.mjs keeps them in state.json)
{
  const T = Object.values((st.ctl || {}).twins || {}).filter(t => t.ret != null && t.parentRet != null), SH = ((st.ctl || {}).shadows || []).filter(x => x.ret != null);
  const av = xs => xs.length ? pc(xs.reduce((a, b) => a + b, 0) / xs.length) : '–', wn = xs => xs.length ? Math.round(xs.filter(x => x > 0).length / xs.length * 100) + '%' : '–';
  out.push(`## Controls`, '| | Count | Avg return | Winners |', '|---|---|---|---|',
    `| Rick signal trades | ${T.length} | ${av(T.map(t => t.parentRet))} | ${wn(T.map(t => t.parentRet))} |`,
    `| Their random twins | ${T.length} | ${av(T.map(t => t.ret))} | ${wn(T.map(t => t.ret))} |`);
  for (const why of ['Big bet by trader', 'Crowded side']) { const r = SH.filter(x => x.why === why).map(x => x.ret);
    out.push(`| Skipped (${why.toLowerCase()}), if taken for 72h | ${r.length} | ${av(r)} | ${wn(r)} |`); }
  out.push('', 'A skip rule is earning its place when the skipped trades average below zero.', '');
}
// Rick's signals: the crowded-side skip, flush entries and his own trade ideas
const S = C.filter(p => p.decision.f && p.decision.f.fundZ !== undefined);
out.push(`## Rick's signals`, head,
  row('Copies', C.filter(p => !p.signal)), row('Own idea: down-flush', C.filter(p => p.signal === 'down-flush')),
  row('Own idea: funding very negative', C.filter(p => p.signal === 'funding very negative')),
  row('Entered after a flush in its favor', S.filter(p => p.decision.f.flushFor === 1)), row('No flush', S.filter(p => p.decision.f.flushFor === 0)),
  row('Other side crowded (funding)', S.filter(p => p.decision.f.crowdOther === 1)),
  row('Own side crowded (only when the skip is off)', S.filter(p => p.decision.f.crowdSame === 1)), '');
out.push(`## By side and wallet`, head, row('Longs', C.filter(p => p.side > 0)), row('Shorts', C.filter(p => p.side < 0)));
for (const a of [...new Set(C.map(p => p.addr))]) out.push(row(names[a] || a.slice(0, 8), C.filter(p => p.addr === a)));
out.push('');

const O = st.open.filter(p => p.decision && p.decision.score != null);
if (O.length) out.push(`Open copies with a decision: ${O.length} (${O.filter(p => p.decision.approve).length} approved). Not counted above until they close.`, '');
out.push(`**When to switch to enforce:** approved clearly ahead of rejected on 50+ closed copies, in both the first and second half of the period. ` +
  `Set \`"decide": {"mode": "enforce"}\` in config.json; the bot picks it up within a minute.`);
console.log(out.join('\n'));
