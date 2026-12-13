import { useEffect, useMemo, useRef, useState } from 'react';
import { AlertCircle, AlertTriangle, Database, Download, FileUp, Loader2, Play, Plus, Search, X } from 'lucide-react';
import { createMeRun, listLiveDbs, listLiveInstances } from '../lib/meApi';
import type { MeLiveDb, MeLiveInstance, MeRunDetail } from '../lib/meApi';
import { listBacktests } from '../lib/btApi';
import { downloadJson } from '../lib/btExport';
import {
  EXECUTION_INTERVALS, MARGIN_FACTOR_REASON, buildSpec, describeSource, downloadName, formFromSpec, formWarnings,
  isOversubscribed, memberFromBacktest, memberFromLive, searchBacktests, sourceKey, standaloneWindowMismatch, totalShare,
} from '../lib/multiExpert';
import type { MeForm, MeMemberForm, StoredBacktestRow } from '../lib/multiExpert';

const inputClass = "w-full px-2 py-1.5 text-sm border border-gray-300 dark:border-gray-600 rounded bg-white dark:bg-gray-700 text-gray-900 dark:text-gray-100 focus:ring-2 focus:ring-blue-500 focus:border-blue-500 disabled:opacity-60";
const labelClass = "block text-xs font-medium text-gray-600 dark:text-gray-300 mb-1";
const sectionClass = "bg-white dark:bg-gray-800 rounded-lg shadow-sm border border-gray-200 dark:border-gray-700 p-4";
const h2 = "text-lg font-semibold text-gray-900 dark:text-gray-100";
const btn = "flex items-center gap-1 px-3 py-1.5 text-sm rounded-lg border border-gray-300 dark:border-gray-600 text-gray-700 dark:text-gray-200 hover:bg-gray-50 dark:hover:bg-gray-700 disabled:opacity-40";
const th = "py-1.5 pr-2";

function Field({ label, hint, children }: { label: string; hint?: React.ReactNode; children: React.ReactNode }) {
  return (
    <label className="block">
      <span className={labelClass}>{label}</span>
      {children}
      {hint && <span className="block text-[11px] text-gray-400 dark:text-gray-500 mt-0.5">{hint}</span>}
    </label>
  );
}

/** A select when the choices are known, a text input otherwise (the options endpoint failed). */
function Choice({ value, onChange, choices, placeholder }: { value: string; onChange: (v: string) => void; choices: string[] | null; placeholder: string }) {
  if (!choices) return <input className={inputClass} value={value} onChange={e => onChange(e.target.value)} placeholder={placeholder} />;
  const all = value && !choices.includes(value) ? [...choices, value] : choices;
  return (
    <select className={inputClass} value={value} onChange={e => onChange(e.target.value)}>
      <option value="">{placeholder}</option>
      {all.map(c => <option key={c} value={c}>{c}{choices.includes(c) ? '' : ' (from the spec)'}</option>)}
    </select>
  );
}

export interface SourceChoices {
  estimatesSources: string[];
  historySources: string[];
}

// ------------------------------------------------------------------ add a live instance

function AddLive({ form, onAdd }: { form: MeForm; onAdd: (ms: MeMemberForm[]) => void }) {
  const [dbs, setDbs] = useState<{ dbs: MeLiveDb[]; missing: MeLiveDb[] } | null>(null);
  const [path, setPath] = useState('');
  const [loaded, setLoaded] = useState<{ db: string; instances: MeLiveInstance[] } | null>(null);
  const [checked, setChecked] = useState<Set<number>>(new Set());
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    listLiveDbs().then(r => { setDbs(r); if (r.dbs.length) setPath(p => p || r.dbs[0].path); })
      .catch(e => setError(`Known trade DBs: ${e instanceof Error ? e.message : String(e)}`));
  }, []);

  const load = async () => {
    setLoading(true);
    setError(null);
    setChecked(new Set());
    try { setLoaded(await listLiveInstances(path.trim())); }
    catch (e) { setLoaded(null); setError(e instanceof Error ? e.message : String(e)); }
    finally { setLoading(false); }
  };

  const added = new Set(form.members.map(m => sourceKey(m.source)));
  const isAdded = (db: string, id: number) => added.has(sourceKey({ live: { db, instance_id: id } }));
  const add = () => {
    if (!loaded) return;
    onAdd(loaded.instances.filter(i => checked.has(i.id) && !isAdded(loaded.db, i.id)).map(i => memberFromLive(loaded.db, i)));
    setChecked(new Set());
  };
  const toggle = (id: number) => setChecked(s => { const n = new Set(s); if (n.has(id)) n.delete(id); else n.add(id); return n; });

  return (
    <div className="border border-gray-200 dark:border-gray-700 rounded-lg p-3">
      <h3 className="text-sm font-semibold text-gray-900 dark:text-gray-100 flex items-center gap-1 mb-2"><Database className="w-4 h-4" /> Add live instance</h3>
      <div className="flex flex-wrap items-end gap-2">
        <Field label="Known trade DB">
          <select className={inputClass} value={dbs?.dbs.some(d => d.path === path) ? path : ''} onChange={e => setPath(e.target.value)}>
            <option value="">{dbs ? (dbs.dbs.length ? 'other (type a path)' : 'none found') : 'loading…'}</option>
            {dbs?.dbs.map(d => <option key={d.path} value={d.path}>{d.label}: {d.path}</option>)}
          </select>
        </Field>
        <div className="flex-1 min-w-64">
          <Field label="Trade DB path">
            <input className={inputClass} value={path} onChange={e => setPath(e.target.value)} placeholder="C:/Users/me/Documents/ba2/trade/db.sqlite" />
          </Field>
        </div>
        <button className={btn} disabled={!path.trim() || loading} onClick={() => void load()}>
          {loading ? <Loader2 className="w-4 h-4 animate-spin" /> : <Search className="w-4 h-4" />} Load
        </button>
      </div>
      {dbs && dbs.missing.length > 0 && (
        <p className="text-[11px] text-gray-400 mt-1">Not found on this machine: {dbs.missing.map(d => `${d.label} (${d.path})`).join(', ')}</p>
      )}
      <p className="text-[11px] text-gray-400 mt-1">Read through a read-only snapshot copy; no credential is returned. Live members run with TODAY's settings for the whole window.</p>
      {error && <p className="mt-2 text-sm text-red-600 whitespace-pre-wrap">{error}</p>}
      {loaded && (
        <div className="mt-3">
          <p className="text-xs text-gray-500 dark:text-gray-400 mb-1 break-all">{loaded.instances.length} instance(s) in <span className="font-mono">{loaded.db}</span></p>
          {loaded.instances.length === 0 ? <p className="text-sm text-gray-500">This DB has no expert instances.</p> : (
            <div className="overflow-x-auto max-h-80 overflow-y-auto">
              <table className="w-full text-xs">
                <thead className="sticky top-0 bg-white dark:bg-gray-800">
                  <tr className="text-left text-gray-500 dark:text-gray-400 border-b border-gray-200 dark:border-gray-700">
                    <th className={th}></th><th className={th}>Id</th><th className={th}>Alias</th><th className={th}>Class</th>
                    <th className={th}>Account</th><th className={th}>Enabled</th><th className={`${th} text-right`}>Share</th>
                    <th className={`${th} text-right`}>Reserve</th><th className={`${th} text-right`}>Priority</th><th className={th}></th>
                  </tr>
                </thead>
                <tbody className="text-gray-800 dark:text-gray-200">
                  {loaded.instances.map(i => {
                    const already = isAdded(loaded.db, i.id);
                    const disabled = !i.backtestable || already;
                    return (
                      <tr key={i.id} className={`border-b border-gray-100 dark:border-gray-700/50 ${disabled ? 'opacity-60' : ''}`} title={i.refusal ?? ''}>
                        <td className={th}><input type="checkbox" disabled={disabled} checked={checked.has(i.id)} onChange={() => toggle(i.id)} /></td>
                        <td className={th}>{i.id}</td>
                        <td className={th}>{i.alias ?? '—'}</td>
                        <td className={th}>{i.expertClass}</td>
                        <td className={th}>{i.accountName ?? (i.accountId != null ? `#${i.accountId}` : '—')}{i.accountProvider ? <span className="text-gray-400"> ({i.accountProvider})</span> : null}</td>
                        <td className={th}>{i.enabled ? 'yes' : 'no'}</td>
                        <td className={`${th} text-right`}>{i.virtualEquityPct == null ? '—' : `${i.virtualEquityPct}%`}</td>
                        <td className={`${th} text-right`} title={i.overallocMinResPctStored ? '' : 'no reserve stored: live reads 0'}>
                          {i.overallocMinResPct}%{i.overallocMinResPctStored ? '' : '*'}
                        </td>
                        <td className={`${th} text-right`}>{i.priority ?? '—'}</td>
                        <td className={`${th} text-[11px]`}>
                          {already ? <span className="text-gray-500">added</span> : !i.backtestable ? <span className="text-red-600">{i.refusal ?? 'not backtestable'}</span> : null}
                        </td>
                      </tr>
                    );
                  })}
                </tbody>
              </table>
            </div>
          )}
          <div className="flex items-center gap-3 mt-2">
            <button className={btn} disabled={checked.size === 0} onClick={add}><Plus className="w-4 h-4" /> Add {checked.size || ''} selected</button>
            <span className="text-[11px] text-gray-400">* no reserve stored (live reads 0). Share, reserve and priority are prefilled from live and stay editable. The other refusals (universe method, rulesets, entries off) surface when you submit.</span>
          </div>
        </div>
      )}
    </div>
  );
}

// ------------------------------------------------------------------ add a stored backtest

function toRow(r: Record<string, unknown>): StoredBacktestRow {
  const s = (v: unknown) => (v == null ? null : String(v));
  return {
    id: Number(r.id), name: s(r.name), expertName: s(r.expertName),
    optimizationId: r.optimizationId == null ? null : Number(r.optimizationId),
    startDate: s(r.startDate), endDate: s(r.endDate), status: s(r.status),
  };
}

function AddBacktest({ form, onAdd }: { form: MeForm; onAdd: (m: MeMemberForm) => void }) {
  const [rows, setRows] = useState<StoredBacktestRow[] | null>(null);
  const [q, setQ] = useState('');
  const [error, setError] = useState<string | null>(null);
  const [open, setOpen] = useState(false);

  useEffect(() => {
    if (!open || rows) return;
    listBacktests().then(r => setRows((r as Record<string, unknown>[]).map(toRow)))
      .catch(e => setError(e instanceof Error ? e.message : String(e)));
  }, [open, rows]);

  const hits = useMemo(() => (rows ? searchBacktests(rows, q) : []), [rows, q]);
  const added = new Set(form.members.map(m => sourceKey(m.source)));

  return (
    <div className="border border-gray-200 dark:border-gray-700 rounded-lg p-3">
      <h3 className="text-sm font-semibold text-gray-900 dark:text-gray-100 flex items-center gap-1 mb-2"><Search className="w-4 h-4" /> Add stored backtest</h3>
      <input className={inputClass} value={q} onFocus={() => setOpen(true)} onChange={e => { setOpen(true); setQ(e.target.value); }}
        placeholder="Search by id (#2191), name or expert" />
      <p className="text-[11px] text-gray-400 mt-1">
        Rebuilt through the re-run path (the row's stored pins apply). An optimization row runs on the spec window; a standalone row only on its own window.
        Its data and account settings must equal the run block.
      </p>
      {error && <p className="mt-2 text-sm text-red-600">{error}</p>}
      {open && !rows && !error && <div className="flex justify-center py-3"><Loader2 className="w-5 h-5 animate-spin text-blue-500" /></div>}
      {open && rows && (
        hits.length === 0 ? <p className="mt-2 text-sm text-gray-500">{rows.length ? 'No stored backtest matches.' : 'This test platform DB has no stored backtests.'}</p> : (
          <div className="mt-2 overflow-x-auto max-h-72 overflow-y-auto">
            <table className="w-full text-xs">
              <thead className="sticky top-0 bg-white dark:bg-gray-800">
                <tr className="text-left text-gray-500 dark:text-gray-400 border-b border-gray-200 dark:border-gray-700">
                  <th className={th}>Id</th><th className={th}>Name</th><th className={th}>Expert</th><th className={th}>Window</th>
                  <th className={th}>Kind</th><th className={th}>Status</th><th className={th}></th>
                </tr>
              </thead>
              <tbody className="text-gray-800 dark:text-gray-200">
                {hits.map(r => {
                  const already = added.has(sourceKey({ backtest: { id: r.id } }));
                  const mismatch = standaloneWindowMismatch(r, form.start.trim(), form.end.trim());
                  return (
                    <tr key={r.id} className="border-b border-gray-100 dark:border-gray-700/50">
                      <td className={th}>#{r.id}</td>
                      <td className={`${th} break-all`}>{r.name ?? '—'}</td>
                      <td className={th}>{r.expertName ?? '—'}</td>
                      <td className={`${th} font-mono whitespace-nowrap`}>{(r.startDate ?? '?').slice(0, 10)} → {(r.endDate ?? '?').slice(0, 10)}</td>
                      <td className={th}>{r.optimizationId != null ? `opt #${r.optimizationId}` : 'standalone'}
                        {mismatch && <span className="block text-yellow-600" title="a standalone row can only be re-run on its own window">window ≠ spec</span>}
                      </td>
                      <td className={th}>{r.status ?? '—'}</td>
                      <td className={th}>
                        {already ? <span className="text-gray-500">added</span>
                          : <button className="text-blue-600 dark:text-blue-400 hover:underline" onClick={() => onAdd(memberFromBacktest(r))}>Add</button>}
                      </td>
                    </tr>
                  );
                })}
              </tbody>
            </table>
          </div>
        )
      )}
    </div>
  );
}

// ------------------------------------------------------------------ the form

interface Props {
  initial: MeForm;
  initialWarnings?: string[];
  /** The data sources the selects offer (null: the options endpoint failed; text inputs instead). */
  choices: SourceChoices | null;
  onCreated: (run: MeRunDetail) => void;
}

/** Create a multi-expert run: window, initial cash, the run block every member runs on, and the members
 * (live instances and stored backtests) with their share, reserve and priority. The server validates the
 * spec (parse_spec) before it queues anything; its refusal is shown verbatim. */
export function MultiExpertForm({ initial, initialWarnings, choices, onCreated }: Props) {
  const [form, setForm] = useState<MeForm>(initial);
  const [importNotes, setImportNotes] = useState<string[]>(initialWarnings ?? []);
  const [importError, setImportError] = useState<string | null>(null);
  const [submitting, setSubmitting] = useState(false);
  const [refusal, setRefusal] = useState<string | null>(null);
  const fileRef = useRef<HTMLInputElement>(null);
  const set = <K extends keyof MeForm>(k: K, v: MeForm[K]) => setForm(f => ({ ...f, [k]: v }));
  const setMember = (key: string, patch: Partial<MeMemberForm>) =>
    setForm(f => ({ ...f, members: f.members.map(m => (m.key === key ? { ...m, ...patch } : m)) }));

  const built = useMemo(() => {
    try { return { spec: buildSpec(form), error: null }; }
    catch (e) { return { spec: null, error: e instanceof Error ? e.message : String(e) }; }
  }, [form]);
  const clientError = built.error ?? (!form.name.trim() ? 'Name is required' : null);
  const warnings = formWarnings(form);
  const total = totalShare(form.members);

  const submit = async () => {
    if (!built.spec || clientError) return;
    setSubmitting(true);
    setRefusal(null);
    try { onCreated(await createMeRun(form.name.trim(), built.spec)); }
    catch (e) { setRefusal(e instanceof Error ? e.message : String(e)); }
    finally { setSubmitting(false); }
  };

  const importFile = async (file: File) => {
    setImportError(null);
    try {
      const { form: f, warnings: w } = formFromSpec(JSON.parse(await file.text()), form.name);
      setForm(f);
      setImportNotes([`Imported ${file.name}.`, ...w]);
      setRefusal(null);
    } catch (e) {
      setImportError(`${file.name}: ${e instanceof Error ? e.message : String(e)}`);
    }
  };

  return (
    <div className="space-y-4">
      <div className={sectionClass}>
        <div className="flex flex-wrap items-center justify-between gap-2 mb-3">
          <h2 className={h2}>Run</h2>
          <div className="flex items-center gap-2">
            <input ref={fileRef} type="file" accept=".json,application/json" className="hidden"
              onChange={e => { const file = e.target.files?.[0]; e.target.value = ''; if (file) void importFile(file); }} />
            <button className={btn} onClick={() => fileRef.current?.click()} title="Fill the form from a spec file (the CLI's --spec format)">
              <FileUp className="w-4 h-4" /> Import spec JSON
            </button>
            <button className={btn} disabled={!built.spec} title={built.error ?? 'Download the spec for ba2-test multi-expert run --spec'}
              onClick={() => built.spec && downloadJson(downloadName(form.name, 'spec'), built.spec)}>
              <Download className="w-4 h-4" /> Export spec JSON
            </button>
          </div>
        </div>
        {importError && <p className="mb-2 text-sm text-red-600 whitespace-pre-wrap">{importError}</p>}
        {importNotes.length > 0 && (
          <div className="mb-3 p-2 rounded border border-blue-200 dark:border-blue-800 bg-blue-50 dark:bg-blue-900/20 text-xs text-blue-900 dark:text-blue-200 flex items-start gap-2">
            <ul className="list-disc ml-4 space-y-0.5 flex-1">{importNotes.map((n, i) => <li key={i}>{n}</li>)}</ul>
            <button onClick={() => setImportNotes([])}><X className="w-3.5 h-3.5" /></button>
          </div>
        )}
        <div className="grid grid-cols-1 md:grid-cols-5 gap-3">
          <div className="md:col-span-2">
            <Field label="Name" hint="Display name of the run (not part of the spec).">
              <input className={inputClass} value={form.name} onChange={e => set('name', e.target.value)} placeholder="deploy-2025h1" />
            </Field>
          </div>
          <Field label="Window start">
            <input type="date" className={inputClass} value={form.start} onChange={e => set('start', e.target.value)} />
          </Field>
          <Field label="Window end">
            <input type="date" className={inputClass} value={form.end} onChange={e => set('end', e.target.value)} />
          </Field>
          <Field label="Initial cash ($)">
            <input className={inputClass} inputMode="decimal" value={form.initialCash} onChange={e => set('initialCash', e.target.value)} />
          </Field>
          <Field label="Margin factor" hint={MARGIN_FACTOR_REASON}>
            <input className={inputClass} value="1.0" disabled readOnly />
          </Field>
        </div>
      </div>

      <div className={sectionClass}>
        <h2 className={h2}>Data and account (run block)</h2>
        <p className="text-xs text-gray-500 dark:text-gray-400 mb-3">
          Every member runs on these. Live members carry none of them; every stored-row member must EQUAL them (copy the values from a member row's rebuilt config).
        </p>
        <div className="grid grid-cols-1 md:grid-cols-4 gap-3">
          <Field label="Execution interval" hint="The fill clock (execution_interval).">
            <input className={inputClass} list="me-intervals" value={form.executionInterval} onChange={e => set('executionInterval', e.target.value)} />
            <datalist id="me-intervals">{EXECUTION_INTERVALS.map(x => <option key={x} value={x} />)}</datalist>
          </Field>
          <Field label="OHLCV history source" hint="ohlcv_history_source">
            <Choice value={form.ohlcvHistorySource} onChange={v => set('ohlcvHistorySource', v)} choices={choices?.historySources ?? null} placeholder="choose…" />
          </Field>
          <Field label="Estimates source" hint="estimates_source (no default: state it)">
            <Choice value={form.estimatesSource} onChange={v => set('estimatesSource', v)} choices={choices?.estimatesSources ?? null} placeholder="choose…" />
          </Field>
          <Field label="Seed">
            <input className={inputClass} inputMode="numeric" value={form.seed} onChange={e => set('seed', e.target.value)} />
          </Field>
        </div>
        <div className="grid grid-cols-1 md:grid-cols-2 gap-3 mt-3">
          <Field label="Account settings (JSON object)"
            hint="account_settings: compared with every stored-row member on all keys but starting_cash, so state the same keys (a key the member has and the run lacks refuses). Omit equity_cap: the run has none.">
            <textarea className={`${inputClass} font-mono text-xs`} rows={9} value={form.accountSettings} onChange={e => set('accountSettings', e.target.value)} spellCheck={false} />
          </Field>
          <div className="space-y-3">
            <div className="grid grid-cols-1 md:grid-cols-2 gap-3">
              <Field label="Screener store" hint="Live screener members only; empty = the canonical local metric store.">
                <input className={inputClass} value={form.screenerStore} onChange={e => set('screenerStore', e.target.value)} />
              </Field>
              <Field label="Screener panel" hint="Live screener members only; empty = this machine's newest daily panel.">
                <input className={inputClass} value={form.screenerPanel} onChange={e => set('screenerPanel', e.target.value)} />
              </Field>
              <Field label="Options cache DB" hint="Required when a member trades options (options_cache_db).">
                <input className={inputClass} value={form.optionsCacheDb} onChange={e => set('optionsCacheDb', e.target.value)} />
              </Field>
              <Field label="Options store" hint="Only when not the default store (options_store).">
                <input className={inputClass} value={form.optionsStore} onChange={e => set('optionsStore', e.target.value)} />
              </Field>
            </div>
            <Field label="Other run keys (JSON object, optional)"
              hint="E.g. option_history_source, or a derived key (subtype, stress_spread_bps, intraday_basis_exclusions, options_parquet_root, options_risk_free_rate) you want compared instead of derived from the stored rows.">
              <textarea className={`${inputClass} font-mono text-xs`} rows={3} value={form.extraRun} onChange={e => set('extraRun', e.target.value)} spellCheck={false} placeholder="{}" />
            </Field>
          </div>
        </div>
      </div>

      <div className={sectionClass}>
        <h2 className={`${h2} mb-3`}>Members</h2>
        {form.members.length === 0 ? (
          <p className="text-sm text-gray-500 dark:text-gray-400 mb-3">No member yet: add live instances or stored backtests below.</p>
        ) : (
          <div className="overflow-x-auto mb-3">
            <table className="w-full text-sm">
              <thead>
                <tr className="text-left text-xs text-gray-500 dark:text-gray-400 border-b border-gray-200 dark:border-gray-700">
                  <th className={th}>#</th><th className={`${th} w-72`}>Label</th><th className={th}>Source</th>
                  <th className={`${th} w-24`}>Share %</th><th className={`${th} w-24`}>Reserve %</th><th className={`${th} w-20`}>Priority</th><th className={th}></th>
                </tr>
              </thead>
              <tbody>
                {form.members.map((m, i) => (
                  <tr key={m.key} className="border-b border-gray-100 dark:border-gray-700/50 align-top">
                    <td className={`${th} text-xs text-gray-500 pt-3`}>{i + 1}</td>
                    <td className={th}><input className={inputClass} value={m.label} onChange={e => setMember(m.key, { label: e.target.value })} placeholder={`member-${i + 1}`} /></td>
                    <td className={`${th} text-xs text-gray-600 dark:text-gray-300 pt-2`}>
                      {m.summary}
                      {m.summary !== describeSource(m.source) && <span className="block text-[11px] text-gray-400 break-all">{describeSource(m.source)}</span>}
                    </td>
                    <td className={th}><input className={inputClass} inputMode="decimal" value={m.share} onChange={e => setMember(m.key, { share: e.target.value })} /></td>
                    <td className={th}><input className={inputClass} inputMode="decimal" value={m.reserve} onChange={e => setMember(m.key, { reserve: e.target.value })} /></td>
                    <td className={th}><input className={inputClass} inputMode="numeric" value={m.priority} onChange={e => setMember(m.key, { priority: e.target.value })} /></td>
                    <td className={`${th} pt-2`}>
                      <button title="Remove" onClick={() => setForm(f => ({ ...f, members: f.members.filter(x => x.key !== m.key) }))}
                        className="p-1 text-gray-500 hover:text-red-600"><X className="w-4 h-4" /></button>
                    </td>
                  </tr>
                ))}
              </tbody>
              <tfoot>
                <tr>
                  <td className={th} colSpan={3}><span className="text-xs text-gray-500">Share = virtual_equity_pct, reserve = overalloc_min_res_pct, priority 1 runs first (equal priorities run in this order).</span></td>
                  <td className={`${th} font-semibold ${isOversubscribed(total) ? 'text-yellow-600' : 'text-gray-900 dark:text-gray-100'}`}>{Math.round(total * 100) / 100}%</td>
                  <td colSpan={3}></td>
                </tr>
              </tfoot>
            </table>
          </div>
        )}
        <div className="grid grid-cols-1 xl:grid-cols-2 gap-3">
          <AddLive form={form} onAdd={ms => setForm(f => ({ ...f, members: [...f.members, ...ms] }))} />
          <AddBacktest form={form} onAdd={m => setForm(f => ({ ...f, members: [...f.members, m] }))} />
        </div>
      </div>

      <div className={sectionClass}>
        {warnings.length > 0 && (
          <ul className="mb-3 text-sm text-amber-700 dark:text-amber-400 space-y-1">
            {warnings.map(w => <li key={w} className="flex items-start gap-1"><AlertTriangle className="w-4 h-4 mt-0.5 shrink-0" /> {w}</li>)}
          </ul>
        )}
        {clientError && (
          <p className="mb-3 text-sm text-gray-600 dark:text-gray-300 flex items-start gap-1"><AlertCircle className="w-4 h-4 mt-0.5 shrink-0" /> {clientError}</p>
        )}
        <div className="flex items-start gap-3">
          <button disabled={!!clientError || submitting} onClick={() => void submit()}
            className="flex items-center gap-2 px-4 py-2 text-sm rounded-lg bg-blue-600 text-white hover:bg-blue-700 disabled:opacity-40 shrink-0">
            {submitting ? <Loader2 className="w-4 h-4 animate-spin" /> : <Play className="w-4 h-4" />} Launch run
          </button>
          <p className="text-xs text-gray-500 dark:text-gray-400 mt-2">
            The combined account runs, then each member alone (a run of N members costs N + 1 backtests; one member costs one). One run at a time.
          </p>
        </div>
        {refusal && (
          <div className="mt-3 p-3 rounded-lg bg-red-50 dark:bg-red-900/30 text-red-700 dark:text-red-200 text-sm">
            <p className="font-semibold mb-1">Refused by the server:</p>
            <pre className="text-xs whitespace-pre-wrap break-all font-mono">{refusal}</pre>
          </div>
        )}
      </div>
    </div>
  );
}
