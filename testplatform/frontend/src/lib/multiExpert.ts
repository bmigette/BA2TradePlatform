// Pure helpers of the Multi-expert pages: the launch form <-> the spec `ba2-test multi-expert run --spec`
// reads (docs/MULTI-EXPERT-BACKTEST.md), the running share total, and the report views (curve overlay,
// conflict filters, reconciliation). The server (parse_spec) is the authority on what a spec may be;
// these helpers only turn form text into the spec's types and say which field is malformed.
import type { MeConflict, MeCurvePoint, MeLiveInstance, MeReconciliation, MeSource, MeSpec, MeSpecMember, MeStatus } from './meApi';

/** The run-block keys the spec requires (multi_expert.RUN_REQUIRED_KEYS). */
export const RUN_REQUIRED_KEYS = ['execution_interval', 'ohlcv_history_source', 'estimates_source', 'account_settings', 'seed'] as const;
/** Optional run-block keys the form has a field for (empty = not sent). The screener keys are
 * multi_expert.RUN_SCREENER_KEYS (read by live screener members only); the option keys are the option
 * data keys an option member needs. Any other run key goes through the "other run keys" JSON. */
export const RUN_FIELD_KEYS = ['screener_store', 'screener_panel', 'options_cache_db', 'options_store'] as const;
type RunFieldKey = typeof RUN_FIELD_KEYS[number];

/** Fill-clock intervals the launcher uses (free text: the engine reads any bar interval). */
export const EXECUTION_INTERVALS = ['5min', '15min', '1h', '1d'];
/** The backtest account is unlevered (parse_spec refuses anything else). */
export const MARGIN_FACTOR = 1.0;
export const MARGIN_FACTOR_REASON = 'The backtest account is unlevered: margin_factor must be 1.0. To model a levered live account, set the initial cash to its equity times the factor.';

/** The doc's example account block: a starting point, to be made EQUAL to the stored-row members'
 * (compared on every key but starting_cash; no equity_cap). */
export const DEFAULT_ACCOUNT_SETTINGS = {
  commission_per_trade: 0.1, slippage_bps: 0.0, spread_bps: 9.0, short_borrow_rate_pa: 0.005,
  option_spread_model: 'pow-2026-09-22', fill_model: 'next_bar_open', hold_assigned_stock: false,
};

export interface MeMemberForm {
  /** React key only; never sent. */
  key: string;
  label: string;
  source: MeSource;
  share: string;
  reserve: string;
  priority: string;
  /** What the member is (class, account, row name): display only, never sent. */
  summary: string;
}

export interface MeForm {
  name: string;
  start: string;
  end: string;
  initialCash: string;
  executionInterval: string;
  ohlcvHistorySource: string;
  estimatesSource: string;
  seed: string;
  /** JSON object text of run.account_settings. */
  accountSettings: string;
  screenerStore: string;
  screenerPanel: string;
  optionsCacheDb: string;
  optionsStore: string;
  /** JSON object text of any other run keys (derived keys you state, option_history_source, ...). */
  extraRun: string;
  members: MeMemberForm[];
}

const FIELD_OF: Record<RunFieldKey, 'screenerStore' | 'screenerPanel' | 'optionsCacheDb' | 'optionsStore'> = {
  screener_store: 'screenerStore', screener_panel: 'screenerPanel',
  options_cache_db: 'optionsCacheDb', options_store: 'optionsStore',
};

let keySeq = 0;
export function newMemberKey(): string {
  keySeq += 1;
  return `m${keySeq}`;
}

export function emptyForm(): MeForm {
  return {
    name: '', start: '', end: '', initialCash: '100000', executionInterval: '5min',
    ohlcvHistorySource: 'alpaca', estimatesSource: '', seed: '42',
    accountSettings: JSON.stringify(DEFAULT_ACCOUNT_SETTINGS, null, 2),
    screenerStore: '', screenerPanel: '', optionsCacheDb: '', optionsStore: '', extraRun: '', members: [],
  };
}

// ------------------------------------------------------------------ sources

/** The identity two members must not share (the server normalises the path the same way on Windows). */
export function sourceKey(src: MeSource): string {
  if ('backtest' in src) return `backtest:${src.backtest.id}`;
  return `live:${src.live.db.replace(/\\/g, '/').toLowerCase()}:${src.live.instance_id}`;
}

export function describeSource(src: MeSource): string {
  if ('backtest' in src) return `stored backtest #${src.backtest.id}`;
  return `live instance #${src.live.instance_id} in ${src.live.db}`;
}

export function memberFromLive(db: string, inst: MeLiveInstance): MeMemberForm {
  const acct = inst.accountName ?? (inst.accountId != null ? `account ${inst.accountId}` : 'no account');
  return {
    key: newMemberKey(),
    label: inst.alias?.trim() || `${inst.expertClass}-${inst.id}`,
    source: { live: { db, instance_id: inst.id } },
    share: inst.virtualEquityPct == null ? '' : String(inst.virtualEquityPct),
    reserve: String(inst.overallocMinResPct),
    priority: inst.priority == null ? '' : String(inst.priority),
    summary: `${inst.expertClass} · live #${inst.id} · ${acct}${inst.enabled ? '' : ' · disabled live'}`,
  };
}

/** A stored backtest row as /api/backtests lists it (the fields this form reads). */
export interface StoredBacktestRow {
  id: number;
  name: string | null;
  expertName: string | null;
  optimizationId: number | null;
  startDate: string | null;
  endDate: string | null;
  status?: string | null;
}

export function memberFromBacktest(bt: StoredBacktestRow): MeMemberForm {
  return {
    key: newMemberKey(),
    label: bt.name?.trim() || `backtest-${bt.id}`,
    source: { backtest: { id: bt.id } },
    share: '', reserve: '0', priority: '1',
    summary: `${bt.expertName ?? 'unknown expert'} · backtest #${bt.id}${bt.name ? ` · ${bt.name}` : ''}`
      + (bt.optimizationId != null ? ` · optimization #${bt.optimizationId}` : ' · standalone'),
  };
}

/** Rows matching a search: an exact id (`#123` or `123`) first, then name / expert substrings. */
export function searchBacktests(rows: StoredBacktestRow[], query: string, limit = 50): StoredBacktestRow[] {
  const q = query.trim().toLowerCase().replace(/^#/, '');
  if (!q) return rows.slice(0, limit);
  const exact = /^\d+$/.test(q) ? rows.filter(r => r.id === Number(q)) : [];
  const rest = rows.filter(r => !exact.includes(r)
    && [String(r.id), r.name ?? '', r.expertName ?? ''].some(v => v.toLowerCase().includes(q)));
  return [...exact, ...rest].slice(0, limit);
}

/** A standalone row can only be re-run on its own window (the resolver refuses another). */
export function standaloneWindowMismatch(bt: StoredBacktestRow, start: string, end: string): boolean {
  if (bt.optimizationId != null || !start || !end) return false;
  return (bt.startDate ?? '').slice(0, 10) !== start || (bt.endDate ?? '').slice(0, 10) !== end;
}

// ------------------------------------------------------------------ shares

function finite(v: string): number | null {
  if (v.trim() === '') return null;
  const n = Number(v);
  return Number.isFinite(n) ? n : null;
}

/** The members' share total (unparseable shares count 0; the build names them). */
export function totalShare(members: Pick<MeMemberForm, 'share'>[]): number {
  return members.reduce((s, m) => s + (finite(m.share) ?? 0), 0);
}

/** Shares may total more than 100% (live allows it); the reserves bind only then. */
export const isOversubscribed = (total: number) => total > 100;

/** Non-blocking remarks about the form (the server decides what it refuses). */
export function formWarnings(f: MeForm): string[] {
  const out: string[] = [];
  const total = totalShare(f.members);
  if (isOversubscribed(total)) {
    out.push(`Shares total ${round2(total)}% (over 100%): members compete for the same cash, and the reserves (overalloc_min_res_pct) bind.`);
  }
  const seen = new Map<string, number>();
  f.members.forEach(m => { const l = m.label.trim(); if (l) seen.set(l, (seen.get(l) ?? 0) + 1); });
  const dup = [...seen].filter(([, n]) => n > 1).map(([l]) => l);
  if (dup.length) out.push(`Label${dup.length > 1 ? 's' : ''} used twice: ${dup.join(', ')} (the report names members by label).`);
  return out;
}

function round2(n: number): number {
  return Math.round(n * 100) / 100;
}

// ------------------------------------------------------------------ form -> spec

function num(v: string, what: string, opts: { int?: boolean; min?: number; max?: number; gt?: number } = {}): number {
  if (v.trim() === '') throw new Error(`${what} is required`);
  const n = Number(v);
  if (!Number.isFinite(n)) throw new Error(`${what}: ${v} is not a number`);
  if (opts.int && !Number.isInteger(n)) throw new Error(`${what}: ${v} is not a whole number`);
  if (opts.min != null && n < opts.min) throw new Error(`${what}: ${v} is below ${opts.min}`);
  if (opts.max != null && n > opts.max) throw new Error(`${what}: ${v} is above ${opts.max}`);
  if (opts.gt != null && !(n > opts.gt)) throw new Error(`${what}: ${v} must be above ${opts.gt}`);
  return n;
}

function jsonObject(text: string, what: string, required: boolean): Record<string, unknown> {
  if (!text.trim()) {
    if (required) throw new Error(`${what} is required (a JSON object)`);
    return {};
  }
  let v: unknown;
  try {
    v = JSON.parse(text);
  } catch (e) {
    throw new Error(`${what} is not valid JSON: ${e instanceof Error ? e.message : String(e)}`);
  }
  if (v === null || typeof v !== 'object' || Array.isArray(v)) throw new Error(`${what} must be a JSON object`);
  return v as Record<string, unknown>;
}

const ISO_DATE = /^\d{4}-\d{2}-\d{2}$/;

/** The spec of the form; throws with a readable message naming the malformed field. The run name is
 * not part of the spec (the API takes it alongside). */
export function buildSpec(f: MeForm): MeSpec {
  for (const [v, what] of [[f.start, 'Window start'], [f.end, 'Window end']] as const) {
    if (!ISO_DATE.test(v.trim())) throw new Error(`${what} must be a date (YYYY-MM-DD)${v.trim() ? `, got ${v}` : ''}`);
  }
  const req = (v: string, what: string) => {
    if (!v.trim()) throw new Error(`${what} is required`);
    return v.trim();
  };
  const run: Record<string, unknown> = {
    execution_interval: req(f.executionInterval, 'Execution interval'),
    ohlcv_history_source: req(f.ohlcvHistorySource, 'OHLCV history source'),
    estimates_source: req(f.estimatesSource, 'Estimates source'),
    account_settings: jsonObject(f.accountSettings, 'Account settings', true),
    seed: num(f.seed, 'Seed', { int: true }),
  };
  for (const k of RUN_FIELD_KEYS) {
    const v = f[FIELD_OF[k]].trim();
    if (v) run[k] = v;
  }
  const extra = jsonObject(f.extraRun, 'Other run keys', false);
  for (const [k, v] of Object.entries(extra)) {
    if (k in run) throw new Error(`Other run keys: ${k} has its own field above; set it there`);
    run[k] = v;
  }
  if (!f.members.length) throw new Error('Add at least one member');
  const members: MeSpecMember[] = f.members.map((m, i) => {
    const who = `Member ${i + 1}${m.label.trim() ? ` (${m.label.trim()})` : ''}`;
    const out: MeSpecMember = {
      source: m.source,
      virtual_equity_pct: num(m.share, `${who} share %`, { min: 0, max: 100 }),
      overalloc_min_res_pct: num(m.reserve, `${who} reserve %`, { min: 0, max: 100 }),
      priority: num(m.priority, `${who} priority`, { int: true, min: 1 }),
    };
    // A blank label is not sent: the server names the member member-<position>.
    return m.label.trim() ? { label: m.label.trim(), ...out } : out;
  });
  return {
    start: f.start.trim(), end: f.end.trim(),
    initial_cash: num(f.initialCash, 'Initial cash', { gt: 0 }),
    margin_factor: MARGIN_FACTOR,
    run, members,
  };
}

// ------------------------------------------------------------------ spec -> form (import, re-run)

const SPEC_KEYS = ['start', 'end', 'initial_cash', 'margin_factor', 'run', 'members'];
/** The member keys the form carries (multi_expert.parse_spec reads these). */
const MEMBER_KEYS = ['source', 'label', 'virtual_equity_pct', 'overalloc_min_res_pct', 'priority'];

function str(v: unknown): string {
  return v == null ? '' : typeof v === 'string' ? v : String(v);
}

function asSource(raw: unknown, where: string): MeSource {
  const src = raw as Record<string, unknown> | null;
  if (src && typeof src === 'object' && !Array.isArray(src)) {
    const b = src.backtest as Record<string, unknown> | undefined;
    const l = src.live as Record<string, unknown> | undefined;
    if (Object.keys(src).length === 1 && b && typeof b === 'object' && typeof b.id === 'number') {
      return { backtest: { id: b.id } };
    }
    if (Object.keys(src).length === 1 && l && typeof l === 'object' && typeof l.db === 'string' && typeof l.instance_id === 'number') {
      return { live: { db: l.db, instance_id: l.instance_id } };
    }
  }
  throw new Error(`${where}: source must be {"backtest": {"id"}} or {"live": {"db", "instance_id"}}, got ${JSON.stringify(raw)}`);
}

/** The form of a spec (an imported spec file, or a stored run's spec for "Re-run with changes"). Keeps
 * `name`. Throws when the document is not a spec; `warnings` lists what the form does NOT carry over. */
export function formFromSpec(raw: unknown, name = ''): { form: MeForm; warnings: string[] } {
  if (raw === null || typeof raw !== 'object' || Array.isArray(raw)) throw new Error('The spec must be a JSON object');
  const spec = raw as Record<string, unknown>;
  if (!('run' in spec) && !('members' in spec)) throw new Error('Not a multi-expert spec: it has no "run" and no "members"');
  const warnings: string[] = [];
  const extraTop = Object.keys(spec).filter(k => !SPEC_KEYS.includes(k));
  if (extraTop.length) warnings.push(`Not carried over (not spec keys): ${extraTop.join(', ')}`);
  if ('margin_factor' in spec && spec.margin_factor !== MARGIN_FACTOR) {
    warnings.push(`The spec's margin_factor ${JSON.stringify(spec.margin_factor)} is replaced by 1.0. ${MARGIN_FACTOR_REASON}`);
  }
  const run = (spec.run && typeof spec.run === 'object' && !Array.isArray(spec.run) ? spec.run : {}) as Record<string, unknown>;
  const rest: Record<string, unknown> = { ...run };
  const take = (k: string) => { const v = rest[k]; delete rest[k]; return v; };
  const acct = take('account_settings');
  const form: MeForm = {
    name,
    start: str(spec.start), end: str(spec.end), initialCash: str(spec.initial_cash),
    executionInterval: str(take('execution_interval')),
    ohlcvHistorySource: str(take('ohlcv_history_source')),
    estimatesSource: str(take('estimates_source')),
    seed: str(take('seed')),
    accountSettings: acct === undefined ? '' : JSON.stringify(acct, null, 2),
    screenerStore: '', screenerPanel: '', optionsCacheDb: '', optionsStore: '', extraRun: '',
    members: [],
  };
  for (const k of RUN_FIELD_KEYS) {
    // Only a non-empty string fits the text field; anything else stays in the other-keys JSON, unchanged.
    if (typeof rest[k] === 'string' && (rest[k] as string).trim()) form[FIELD_OF[k]] = str(take(k));
  }
  if (Object.keys(rest).length) form.extraRun = JSON.stringify(rest, null, 2);
  const members = Array.isArray(spec.members) ? spec.members : [];
  form.members = members.map((m, i) => {
    const where = `member ${i + 1}`;
    if (m === null || typeof m !== 'object' || Array.isArray(m)) throw new Error(`${where} must be an object`);
    const o = m as Record<string, unknown>;
    const source = asSource(o.source, where);
    const extra = Object.keys(o).filter(k => !MEMBER_KEYS.includes(k));
    if (extra.length) {
      const label = typeof o.label === 'string' && o.label.trim() ? ` (${o.label.trim()})` : '';
      warnings.push(`${where}${label}: not carried over (not member keys): ${extra.join(', ')}`);
    }
    return {
      key: newMemberKey(), label: str(o.label), source,
      share: str(o.virtual_equity_pct), reserve: str(o.overalloc_min_res_pct), priority: str(o.priority),
      summary: describeSource(source),
    };
  });
  return { form, warnings };
}

/** File name of a downloaded document (`<name>.spec.json`, `<name>.report.json`). */
export function downloadName(name: string, kind: 'spec' | 'report'): string {
  const base = name.trim().replace(/[^A-Za-z0-9._-]+/g, '_').replace(/^_+|_+$/g, '') || 'multi-expert';
  return `${base}.${kind}.json`;
}

// ------------------------------------------------------------------ report views

export interface OverlayPoint { date: string; combined: number | null; sum: number | null; }

/** The combined curve and the standalone-sum curve on the union of their dates (a curve without a
 * point on a date is null there: the chart connects across it). */
export function overlayCurves(combined: MeCurvePoint[], sum: MeCurvePoint[]): OverlayPoint[] {
  const byDate = new Map<string, OverlayPoint>();
  const at = (d: string) => {
    let p = byDate.get(d);
    if (!p) { p = { date: d, combined: null, sum: null }; byDate.set(d, p); }
    return p;
  };
  combined.forEach(p => { at(String(p.date)).combined = p.equity; });
  sum.forEach(p => { at(String(p.date)).sum = p.equity; });
  return [...byDate.values()].sort((a, b) => (a.date < b.date ? -1 : a.date > b.date ? 1 : 0));
}

/** At most `max` points for the chart: every k-th point, the first and the last always kept. */
export function thin<T>(points: T[], max = 1500): T[] {
  if (points.length <= max) return points;
  const step = Math.ceil(points.length / max);
  const out = points.filter((_, i) => i % step === 0);
  if (out[out.length - 1] !== points[points.length - 1]) out.push(points[points.length - 1]);
  return out;
}

/** The member a conflict names (an account-level event, e.g. a margin call, names none). */
export function conflictMember(c: MeConflict): string {
  if (c.member) return c.member;
  return c.instance_id == null ? '(account)' : `instance ${c.instance_id}`;
}

export function conflictReason(c: MeConflict): string {
  return typeof c.reason === 'string' && c.reason ? c.reason : '';
}

export interface ConflictFilter { member: string; kind: string; reason: string; }

export function conflictFacets(cs: MeConflict[]): { members: string[]; kinds: string[]; reasons: string[] } {
  const uniq = (xs: string[]) => [...new Set(xs.filter(Boolean))].sort();
  return { members: uniq(cs.map(conflictMember)), kinds: uniq(cs.map(c => c.kind)), reasons: uniq(cs.map(conflictReason)) };
}

/** Empty filter fields match everything. */
export function filterConflicts(cs: MeConflict[], f: ConflictFilter): MeConflict[] {
  return cs.filter(c => (!f.member || conflictMember(c) === f.member)
    && (!f.kind || c.kind === f.kind)
    && (!f.reason || conflictReason(c) === f.reason));
}

/** The conflict fields the table has no column for, as `key=value` (the record stays complete). */
export const CONFLICT_COLUMNS = ['at', 'kind', 'instance_id', 'member', 'symbol', 'stage', 'reason', 'quantity', 'wanted'];
export function conflictDetail(c: MeConflict): string {
  return Object.entries(c).filter(([k]) => !CONFLICT_COLUMNS.includes(k))
    .map(([k, v]) => `${k}=${typeof v === 'number' ? fmtPlain(v) : typeof v === 'string' ? v : JSON.stringify(v)}`).join(' · ');
}

function fmtPlain(v: number): string {
  return Number.isInteger(v) ? String(v) : v.toFixed(2);
}

/** A residual worth flagging: one cent or more. */
export function residualIsMaterial(r: Pick<MeReconciliation, 'unattributed_pnl_residual'> | null | undefined): boolean {
  return r != null && Number.isFinite(r.unattributed_pnl_residual) && Math.abs(r.unattributed_pnl_residual) >= 0.01;
}

export function fmtMoney(v: number | null | undefined, signed = false): string {
  if (v == null || !Number.isFinite(v)) return '—';
  const s = Math.abs(v).toLocaleString(undefined, { minimumFractionDigits: 2, maximumFractionDigits: 2 });
  return `${v < 0 ? '-' : signed && v > 0 ? '+' : ''}$${s}`;
}

export const ME_ACTIVE: MeStatus[] = ['pending', 'running'];

/** Request sequencing for a page that polls and also acts (cancel): every request takes `next()`, and
 * its response is applied only while `isLatest` (no request started after it), so a poll answered
 * after a cancel never puts the stale "running" row back. */
export function makeSequencer(): { next: () => number; isLatest: (id: number) => boolean } {
  let latest = 0;
  return {
    next: () => { latest += 1; return latest; },
    isLatest: (id: number) => id === latest,
  };
}

// Solid pills (white text), as the walk-forward and optimization tables.
export const ME_STATUS_STYLES: Record<MeStatus, string> = {
  pending: 'bg-amber-600 text-white border-amber-600',
  running: 'bg-blue-600 text-white border-blue-600',
  completed: 'bg-emerald-600 text-white border-emerald-600',
  failed: 'bg-red-600 text-white border-red-600',
  cancelled: 'bg-slate-500 text-white border-slate-500',
};
