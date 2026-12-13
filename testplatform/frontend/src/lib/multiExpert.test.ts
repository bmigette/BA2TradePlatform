import { describe, it, expect } from 'vitest';
import {
  buildSpec, conflictDetail, conflictFacets, conflictMember, downloadName, emptyForm, filterConflicts, formFromSpec,
  formWarnings, isOversubscribed, memberFromBacktest, memberFromLive, overlayCurves, residualIsMaterial, searchBacktests,
  makeSequencer, sourceKey, standaloneWindowMismatch, thin, totalShare,
} from './multiExpert';
import type { MeForm, StoredBacktestRow } from './multiExpert';
import type { MeConflict, MeLiveInstance, MeSpec } from './meApi';

// The doc's example spec (docs/MULTI-EXPERT-BACKTEST.md).
const SPEC: MeSpec = {
  start: '2025-03-01', end: '2025-06-30', initial_cash: 1000, margin_factor: 1,
  run: {
    execution_interval: '5min', ohlcv_history_source: 'alpaca', estimates_source: 'alphavantage',
    account_settings: { commission_per_trade: 0.1, slippage_bps: 0, spread_bps: 9, fill_model: 'next_bar_open', hold_assigned_stock: false },
    seed: 42,
    screener_store: 'C:/stores/metric', options_cache_db: 'C:/o/cache.db',
    stress_spread_bps: 25, intraday_basis_exclusions: ['X'],
  },
  members: [
    { label: 'DS live', source: { live: { db: 'C:/Users/me/Documents/ba2/trade/db.sqlite', instance_id: 7 } },
      virtual_equity_pct: 50, overalloc_min_res_pct: 10, priority: 2 },
    { label: 'ICB TOP4', source: { backtest: { id: 2191 } }, virtual_equity_pct: 50, overalloc_min_res_pct: 0, priority: 1 },
  ],
};

function form(over: Partial<MeForm> = {}): MeForm {
  return { ...formFromSpec(SPEC, 'run-a').form, ...over };
}

describe('buildSpec', () => {
  it('builds the spec the CLI reads, with margin_factor fixed at 1.0', () => {
    const spec = buildSpec(form());
    expect(spec).toEqual(SPEC);
    expect(spec.margin_factor).toBe(1);
  });

  it('puts the explicit run fields and the other-keys JSON into run, and omits empty fields', () => {
    const spec = buildSpec(form({ screenerStore: '', optionsCacheDb: '', screenerPanel: ' C:/panel ', extraRun: '{"subtype": "daily_expert"}' }));
    expect(spec.run.screener_store).toBeUndefined();
    expect(spec.run.options_cache_db).toBeUndefined();
    expect(spec.run.screener_panel).toBe('C:/panel');
    expect(spec.run.subtype).toBe('daily_expert');
    expect(spec.run.stress_spread_bps).toBeUndefined();
  });

  it('refuses an other-run key that its own (filled) field also sets', () => {
    expect(() => buildSpec(form({ extraRun: '{"seed": 1}' }))).toThrow(/seed has its own field/);
    expect(() => buildSpec(form({ screenerPanel: 'p', extraRun: '{"screener_panel": "x"}' }))).toThrow(/screener_panel has its own field/);
    // An empty field leaves the key to the JSON (a non-string value cannot be typed into the field).
    expect(buildSpec(form({ screenerPanel: '', extraRun: '{"screener_panel": null}' })).run.screener_panel).toBeNull();
  });

  it('names the malformed field', () => {
    expect(() => buildSpec(form({ start: '2025/03/01' }))).toThrow(/Window start must be a date/);
    expect(() => buildSpec(form({ initialCash: '0' }))).toThrow(/Initial cash: 0 must be above 0/);
    expect(() => buildSpec(form({ seed: '4.5' }))).toThrow(/Seed: 4.5 is not a whole number/);
    expect(() => buildSpec(form({ estimatesSource: '' }))).toThrow(/Estimates source is required/);
    expect(() => buildSpec(form({ accountSettings: '[1]' }))).toThrow(/Account settings must be a JSON object/);
    expect(() => buildSpec(form({ accountSettings: '{' }))).toThrow(/Account settings is not valid JSON/);
    expect(() => buildSpec(form({ members: [] }))).toThrow(/at least one member/);
    const f = form();
    f.members[1] = { ...f.members[1], share: '120' };
    expect(() => buildSpec(f)).toThrow(/Member 2 \(ICB TOP4\) share %: 120 is above 100/);
    f.members[1] = { ...f.members[1], share: '50', priority: '0' };
    expect(() => buildSpec(f)).toThrow(/priority: 0 is below 1/);
  });

  it('omits a blank label (the server names it member-<n>)', () => {
    const f = form();
    f.members[0] = { ...f.members[0], label: '  ' };
    expect('label' in buildSpec(f).members[0]).toBe(false);
  });
});

describe('formFromSpec', () => {
  it('round-trips a spec through the form', () => {
    const { form: f, warnings } = formFromSpec(SPEC, 'kept');
    expect(warnings).toEqual([]);
    expect(f.name).toBe('kept');
    expect(f.screenerStore).toBe('C:/stores/metric');
    expect(JSON.parse(f.extraRun)).toEqual({ stress_spread_bps: 25, intraday_basis_exclusions: ['X'] });
    expect(buildSpec(f)).toEqual(SPEC);
    // ... and a form through the spec (keys and summaries are display-only).
    const again = formFromSpec(buildSpec(f), 'kept').form;
    const strip = (x: MeForm) => ({ ...x, members: x.members.map(m => ({ ...m, key: '', summary: '' })) });
    expect(strip(again)).toEqual(strip(f));
  });

  it('warns about what it does not carry over', () => {
    const { form: f, warnings } = formFromSpec({ ...SPEC, margin_factor: 2, note: 'x' });
    expect(warnings.join('\n')).toMatch(/Not carried over \(not spec keys\): note/);
    expect(warnings.join('\n')).toMatch(/margin_factor 2 is replaced by 1.0/);
    expect(buildSpec(f).margin_factor).toBe(1);
  });

  it('keeps a non-string screener/option value in the other-keys JSON, unchanged', () => {
    const f = formFromSpec({ ...SPEC, run: { ...SPEC.run, options_store: null } }).form;
    expect(f.optionsStore).toBe('');
    expect(JSON.parse(f.extraRun).options_store).toBeNull();
  });

  it('refuses what is not a spec', () => {
    expect(() => formFromSpec([])).toThrow(/JSON object/);
    expect(() => formFromSpec({ a: 1 })).toThrow(/Not a multi-expert spec/);
    expect(() => formFromSpec({ ...SPEC, members: [{ source: { foo: 1 } }] })).toThrow(/member 1: source must be/);
  });

  it('warns about the per-member keys it does not carry over', () => {
    const members = [{ ...SPEC.members[0], note: 'x', weight: 2 }, SPEC.members[1]];
    const { form: f, warnings } = formFromSpec({ ...SPEC, members });
    expect(warnings).toEqual(['member 1 (DS live): not carried over (not member keys): note, weight']);
    expect(f.members).toHaveLength(2);
    expect(formFromSpec(SPEC).warnings).toEqual([]);
  });
});

describe('shares', () => {
  it('totals the shares and flags over 100%', () => {
    expect(totalShare([{ share: '60' }, { share: '60' }, { share: '' }, { share: 'x' }])).toBe(120);
    expect(isOversubscribed(100)).toBe(false);
    expect(isOversubscribed(100.01)).toBe(true);
  });

  it('warns about oversubscription and duplicate labels', () => {
    const f = form();
    f.members[0] = { ...f.members[0], share: '70', label: 'same' };
    f.members[1] = { ...f.members[1], label: 'same' };
    const w = formWarnings(f).join('\n');
    expect(w).toMatch(/Shares total 120% \(over 100%\)/);
    expect(w).toMatch(/used twice: same/);
    expect(formWarnings(form())).toEqual([]);
  });
});

describe('members', () => {
  const inst: MeLiveInstance = {
    id: 5, alias: 'wheel', expertClass: 'DeterministicScorer', enabled: true, accountId: 2, accountName: 'Paper',
    accountProvider: 'alpaca', priority: 3, virtualEquityPct: 40, overallocMinResPct: 15, overallocMinResPctStored: true,
    backtestable: true, refusal: null,
  };

  it('prefills a live member from the live instance', () => {
    const m = memberFromLive('C:\\ba2\\db.sqlite', inst);
    expect(m).toMatchObject({ label: 'wheel', share: '40', reserve: '15', priority: '3',
      source: { live: { db: 'C:\\ba2\\db.sqlite', instance_id: 5 } } });
    expect(memberFromLive('d', { ...inst, alias: null }).label).toBe('DeterministicScorer-5');
    // an unreadable share / priority (listed not backtestable) prefills an empty field, never 'null'
    expect(memberFromLive('d', { ...inst, virtualEquityPct: null, priority: null })).toMatchObject({ share: '', priority: '' });
  });

  it('identifies a source the way the server does (path case and slashes)', () => {
    expect(sourceKey({ live: { db: 'C:\\BA2\\db.sqlite', instance_id: 5 } }))
      .toBe(sourceKey({ live: { db: 'c:/ba2/db.sqlite', instance_id: 5 } }));
    expect(sourceKey({ backtest: { id: 5 } })).not.toBe(sourceKey({ live: { db: 'x', instance_id: 5 } }));
  });

  const rows: StoredBacktestRow[] = [
    { id: 12, name: 'fr-S2 top1', expertName: 'FMPRating', optimizationId: 3, startDate: '2020-01-01', endDate: '2024-12-31' },
    { id: 123, name: 'ICB alone', expertName: 'InsiderClusterBuy', optimizationId: null, startDate: '2025-03-01T00:00:00', endDate: '2025-06-30T00:00:00' },
    { id: 7, name: null, expertName: 'FMPRating', optimizationId: null, startDate: null, endDate: null },
  ];

  it('searches stored rows by id (exact first), name and expert', () => {
    expect(searchBacktests(rows, '12').map(r => r.id)).toEqual([12, 123]);
    expect(searchBacktests(rows, '#123').map(r => r.id)).toEqual([123]);
    expect(searchBacktests(rows, 'fmprating').map(r => r.id)).toEqual([12, 7]);
    expect(searchBacktests(rows, '', 2).map(r => r.id)).toEqual([12, 123]);
  });

  it('flags a standalone row outside its own window only', () => {
    expect(standaloneWindowMismatch(rows[1], '2025-03-01', '2025-06-30')).toBe(false);
    expect(standaloneWindowMismatch(rows[1], '2025-01-01', '2025-06-30')).toBe(true);
    expect(standaloneWindowMismatch(rows[0], '2025-01-01', '2025-06-30')).toBe(false);
  });

  it('prefills a stored-row member with its name and no share', () => {
    expect(memberFromBacktest(rows[0])).toMatchObject({ label: 'fr-S2 top1', share: '', reserve: '0', priority: '1',
      source: { backtest: { id: 12 } } });
    expect(memberFromBacktest(rows[2]).label).toBe('backtest-7');
  });
});

describe('report views', () => {
  it('overlays the two curves on the union of their dates', () => {
    expect(overlayCurves(
      [{ date: '2025-01-03', equity: 101 }, { date: '2025-01-02', equity: 100 }],
      [{ date: '2025-01-02', equity: 100 }, { date: '2025-01-06', equity: 99 }],
    )).toEqual([
      { date: '2025-01-02', combined: 100, sum: 100 },
      { date: '2025-01-03', combined: 101, sum: null },
      { date: '2025-01-06', combined: null, sum: 99 },
    ]);
  });

  it('thins a long curve and keeps both ends', () => {
    const pts = Array.from({ length: 10 }, (_, i) => i);
    expect(thin(pts, 20)).toBe(pts);
    const t = thin(pts, 4);
    expect(t[0]).toBe(0);
    expect(t[t.length - 1]).toBe(9);
    expect(t.length).toBeLessThanOrEqual(5);
  });

  const cs: MeConflict[] = [
    { at: '2025-01-02T10:00:00', kind: 'entry_clamped', instance_id: 1, member: 'A', symbol: 'AAPL', reason: 'shared cash / buying power', own_room: 500.123, cash: 100 },
    { at: '2025-01-03T10:00:00', kind: 'entry_refused', instance_id: 2, member: 'B', symbol: 'MSFT', reason: "other members' reserve" },
    { at: '2025-01-04T10:00:00', kind: 'margin_call_liquidation', instance_id: null, member: null },
  ];

  it('filters conflicts by member, kind and reason', () => {
    expect(conflictFacets(cs)).toEqual({
      members: ['(account)', 'A', 'B'], kinds: ['entry_clamped', 'entry_refused', 'margin_call_liquidation'],
      reasons: ['other members\' reserve', 'shared cash / buying power'],
    });
    expect(filterConflicts(cs, { member: '', kind: '', reason: '' })).toHaveLength(3);
    expect(filterConflicts(cs, { member: 'A', kind: '', reason: '' }).map(c => c.symbol)).toEqual(['AAPL']);
    expect(filterConflicts(cs, { member: '', kind: '', reason: "other members' reserve" }).map(c => c.symbol)).toEqual(['MSFT']);
    expect(filterConflicts(cs, { member: '(account)', kind: 'margin_call_liquidation', reason: '' })).toHaveLength(1);
    expect(conflictMember(cs[2])).toBe('(account)');
  });

  it('shows the fields without a column as key=value', () => {
    expect(conflictDetail(cs[0])).toBe('own_room=500.12 · cash=100');
  });

  it('flags a residual of a cent or more', () => {
    expect(residualIsMaterial({ unattributed_pnl_residual: 0.004 })).toBe(false);
    expect(residualIsMaterial({ unattributed_pnl_residual: -0.01 })).toBe(true);
    expect(residualIsMaterial(null)).toBe(false);
  });

  it('names downloads after the run', () => {
    expect(downloadName('my run / 2025', 'spec')).toBe('my_run_2025.spec.json');
    expect(downloadName('  ', 'report')).toBe('multi-expert.report.json');
  });

  it('starts an empty form with the required run keys prefilled where the doc gives one', () => {
    const f = emptyForm();
    expect(f.executionInterval).toBe('5min');
    expect(f.estimatesSource).toBe('');
    expect(JSON.parse(f.accountSettings).fill_model).toBe('next_bar_open');
  });
});

describe('makeSequencer', () => {
  it('applies only the response of the latest request', () => {
    const seq = makeSequencer();
    const poll = seq.next();
    const cancel = seq.next();             // the user cancels while the poll is in flight
    expect(seq.isLatest(poll)).toBe(false);  // the stale "running" poll response is ignored
    expect(seq.isLatest(cancel)).toBe(true);
    const nextPoll = seq.next();
    expect(seq.isLatest(cancel)).toBe(false);
    expect(seq.isLatest(nextPoll)).toBe(true);
  });
});
