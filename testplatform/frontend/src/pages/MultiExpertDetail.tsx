import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { Link, useNavigate, useParams } from 'react-router-dom';
import { AlertCircle, AlertTriangle, ArrowLeft, Download, Loader2, RefreshCw, Repeat, Square, Trash2, X } from 'lucide-react';
import {
  Area, AreaChart, CartesianGrid, Legend, Line, LineChart, ResponsiveContainer, Tooltip as RechartsTooltip, XAxis, YAxis,
} from 'recharts';
import { cancelMeRun, deleteMeRun, getMeRun } from '../lib/meApi';
import type { MeConflict, MeReport, MeRunDetail, MeSource, MeSummary } from '../lib/meApi';
import { fmtDd, fmtPct } from '../lib/walkForward';
import {
  CONFLICT_COLUMNS, ME_ACTIVE, conflictDetail, conflictFacets, conflictMember, downloadName, filterConflicts, fmtMoney,
  makeSequencer, overlayCurves, residualIsMaterial, thin,
} from '../lib/multiExpert';
import type { ConflictFilter } from '../lib/multiExpert';
import { downloadJson } from '../lib/btExport';
import { MeStatusBadge, OversubscribedBadge } from '../components/MeStatusBadge';

const card = "bg-white dark:bg-gray-800 rounded-lg shadow-sm border border-gray-200 dark:border-gray-700 p-4";
const h2 = "text-lg font-semibold text-gray-900 dark:text-gray-100 mb-3";
const th = "py-1.5 pr-3";
const selectClass = "px-2 py-1 text-sm border border-gray-300 dark:border-gray-600 rounded bg-white dark:bg-gray-700 text-gray-900 dark:text-gray-100";
const btn = "flex items-center gap-1 px-3 py-1.5 text-sm rounded-lg border border-gray-300 dark:border-gray-600 text-gray-700 dark:text-gray-200 hover:bg-gray-50 dark:hover:bg-gray-700 disabled:opacity-40";
const CONFLICT_PAGE = 500;

const tone = (v: number | null | undefined) => (v == null ? '' : v >= 0 ? 'text-green-600' : 'text-red-600');

function fmtWhen(iso: string | null): string {
  if (!iso) return '—';
  const t = Date.parse(iso);
  return Number.isFinite(t) ? new Date(t).toLocaleString() : iso;
}

function fmtDate(d: string): string {
  return String(d).slice(0, 10);
}

function Stat({ label, value, tone: t, extra }: { label: string; value: string; tone?: string; extra?: React.ReactNode }) {
  return (
    <div className="bg-gray-50 dark:bg-gray-900/40 rounded-lg p-3 text-center">
      <p className="text-xs text-gray-500 dark:text-gray-400">{label}</p>
      <p className={`text-lg font-bold ${t || 'text-gray-900 dark:text-gray-100'}`}>{value}</p>
      {extra}
    </div>
  );
}

function Empty({ children }: { children: React.ReactNode }) {
  return <p className="text-sm text-gray-500 dark:text-gray-400">{children}</p>;
}

function SourceCell({ src }: { src: MeSource | undefined }) {
  if (!src) return <span>—</span>;
  if ('backtest' in src) {
    return <Link to={`/backtesting?backtest=${src.backtest.id}`} className="text-blue-600 dark:text-blue-400 hover:underline">backtest #{src.backtest.id}</Link>;
  }
  return <span title={src.live.db}>live #{src.live.instance_id} <span className="text-gray-400 font-mono text-[11px] break-all">{src.live.db}</span></span>;
}

function Headline({ rep }: { rep: MeReport }) {
  const c = rep.combined;
  return (
    <div className="grid grid-cols-2 md:grid-cols-4 xl:grid-cols-7 gap-3">
      <Stat label="CAR" value={fmtPct(c.annualized_return)} tone={tone(c.annualized_return)} />
      <Stat label="Total return" value={fmtPct(c.total_return)} tone={tone(c.total_return)} />
      <Stat label="Max drawdown" value={fmtDd(c.max_drawdown)} />
      <Stat label="Profit" value={fmtMoney(c.profit, true)} tone={tone(c.profit)} />
      <Stat label="Final equity" value={fmtMoney(c.final_equity)} />
      <Stat label="Trades" value={c.total_trades == null ? '—' : String(c.total_trades)} />
      <Stat label="Total share" value={rep.spec?.total_share_pct == null ? '—' : `${rep.spec.total_share_pct.toFixed(1)}%`}
        tone={rep.spec?.oversubscribed ? 'text-yellow-600' : undefined}
        extra={rep.spec?.oversubscribed ? <div className="mt-1"><OversubscribedBadge /></div> : null} />
    </div>
  );
}

function Charts({ rep }: { rep: MeReport }) {
  const overlay = useMemo(() => thin(overlayCurves(rep.combined?.equity_curve ?? [], rep.standalone?.sum?.equity_curve ?? [])),
    [rep]);
  const dd = useMemo(() => thin(rep.combined?.drawdown_curve ?? []), [rep]);
  if (!overlay.length) return <Empty>The report has no equity curve.</Empty>;
  const money = (v: number) => `$${Number(v).toLocaleString(undefined, { maximumFractionDigits: 0 })}`;
  return (
    <>
      <div className="h-72">
        <ResponsiveContainer width="100%" height="100%">
          <LineChart data={overlay}>
            <CartesianGrid strokeDasharray="3 3" stroke="#374151" />
            <XAxis dataKey="date" tick={{ fontSize: 11 }} interval="preserveStartEnd" tickFormatter={fmtDate} />
            <YAxis domain={['auto', 'auto']} width={70} tick={{ fontSize: 11 }} tickFormatter={(v: number) => `$${(v / 1000).toFixed(1)}k`} />
            <RechartsTooltip labelFormatter={l => fmtDate(String(l))}
              formatter={(v, name) => [v == null ? '—' : money(Number(v)), name === 'combined' ? 'Combined account' : 'Standalone sum']} />
            <Legend formatter={v => (v === 'combined' ? 'Combined account' : 'Standalone sum (each member alone, P&L summed)')} />
            <Line type="monotone" dataKey="combined" stroke="#3b82f6" dot={false} strokeWidth={2} connectNulls isAnimationActive={false} />
            <Line type="monotone" dataKey="sum" stroke="#f59e0b" dot={false} strokeWidth={1.5} strokeDasharray="5 3" connectNulls isAnimationActive={false} />
          </LineChart>
        </ResponsiveContainer>
      </div>
      <p className="text-xs font-medium text-gray-500 dark:text-gray-400 mt-4 mb-1">Combined drawdown</p>
      {dd.length ? (
        <div className="h-40">
          <ResponsiveContainer width="100%" height="100%">
            <AreaChart data={dd}>
              <CartesianGrid strokeDasharray="3 3" stroke="#374151" />
              <XAxis dataKey="date" tick={{ fontSize: 11 }} interval="preserveStartEnd" tickFormatter={fmtDate} />
              <YAxis width={70} tick={{ fontSize: 11 }} tickFormatter={(v: number) => `${v.toFixed(0)}%`} />
              <RechartsTooltip labelFormatter={l => fmtDate(String(l))} formatter={v => [`${Number(v).toFixed(2)}%`, 'Drawdown']} />
              <Area type="monotone" dataKey="drawdown" stroke="#ef4444" fill="#ef4444" fillOpacity={0.25} isAnimationActive={false} />
            </AreaChart>
          </ResponsiveContainer>
        </div>
      ) : <Empty>The report has no drawdown curve.</Empty>}
    </>
  );
}

function MembersTable({ rep }: { rep: MeReport }) {
  const rows = rep.members ?? [];
  if (!rows.length) return <Empty>The report lists no member rows.</Empty>;
  return (
    <div className="overflow-x-auto">
      <table className="w-full text-xs">
        <thead>
          <tr className="text-left text-gray-500 dark:text-gray-400 border-b border-gray-200 dark:border-gray-700">
            <th className={th}>Label</th><th className={th}>Class</th><th className={th}>Source</th>
            <th className={`${th} text-right`}>Share</th><th className={`${th} text-right`}>Reserve</th>
            <th className={`${th} text-right`}>Priority</th><th className={`${th} text-right`}>P&amp;L</th>
            <th className={`${th} text-right`}>Trades</th><th className={`${th} text-right`}>Avg capital in use</th>
            <th className={`${th} text-right`}>Peak capital in use</th><th className={th}>Notes</th>
          </tr>
        </thead>
        <tbody>
          {rows.map(m => (
            <tr key={m.instance_id} className="border-b border-gray-100 dark:border-gray-700/50 text-gray-800 dark:text-gray-200 align-top">
              <td className={`${th} font-medium`}>{m.label}</td>
              <td className={th}>{m.class}</td>
              <td className={th}><SourceCell src={m.source} /></td>
              <td className={`${th} text-right`}>{m.virtual_equity_pct}%</td>
              <td className={`${th} text-right`}>{m.overalloc_min_res_pct}%</td>
              <td className={`${th} text-right`}>{m.priority}</td>
              <td className={`${th} text-right font-medium ${tone(m.pnl)}`}>{fmtMoney(m.pnl, true)}</td>
              <td className={`${th} text-right`}>{m.trades}</td>
              <td className={`${th} text-right`}>{fmtMoney(m.avg_capital_in_use)}</td>
              <td className={`${th} text-right`}>{fmtMoney(m.peak_capital_in_use)}</td>
              <td className={th}>
                {m.notes?.length ? (
                  <details>
                    <summary className="cursor-pointer text-gray-500">{m.notes.length} note{m.notes.length > 1 ? 's' : ''}</summary>
                    <ul className="list-disc ml-4 mt-1 space-y-0.5 max-w-xl">{m.notes.map((n, i) => <li key={i}>{n}</li>)}</ul>
                  </details>
                ) : '—'}
              </td>
            </tr>
          ))}
        </tbody>
      </table>
      <p className="text-[11px] text-gray-400 mt-2">
        P&amp;L and trades are the account's round trips attributed to the member owning the transaction; capital in use is sampled at each session close.
        With no equity cap these are attribution figures, not separate accounts.
      </p>
    </div>
  );
}

function SummaryCells({ s }: { s: Partial<MeSummary> | undefined }) {
  return (
    <>
      <td className={`${th} text-right ${tone(s?.total_return)}`}>{fmtPct(s?.total_return)}</td>
      <td className={`${th} text-right ${tone(s?.annualized_return)}`}>{fmtPct(s?.annualized_return)}</td>
      <td className={`${th} text-right`}>{fmtDd(s?.max_drawdown)}</td>
      <td className={`${th} text-right ${tone(s?.profit)}`}>{fmtMoney(s?.profit, true)}</td>
      <td className={`${th} text-right`}>{fmtMoney(s?.final_equity)}</td>
      <td className={`${th} text-right`}>{s?.total_trades ?? '—'}</td>
    </>
  );
}

function StandaloneTable({ rep }: { rep: MeReport }) {
  const st = rep.standalone;
  if (!st) return <Empty>The report has no standalone section.</Empty>;
  const gap = st.gap;
  return (
    <div className="overflow-x-auto">
      <table className="w-full text-xs">
        <thead>
          <tr className="text-left text-gray-500 dark:text-gray-400 border-b border-gray-200 dark:border-gray-700">
            <th className={th}>Run</th><th className={`${th} text-right`}>Total return</th><th className={`${th} text-right`}>CAR</th>
            <th className={`${th} text-right`}>Max DD</th><th className={`${th} text-right`}>Profit</th>
            <th className={`${th} text-right`}>Final equity</th><th className={`${th} text-right`}>Trades</th>
          </tr>
        </thead>
        <tbody className="text-gray-800 dark:text-gray-200">
          {(st.members ?? []).map(m => (
            <tr key={m.instance_id} className="border-b border-gray-100 dark:border-gray-700/50">
              <td className={th}>{m.label} <span className="text-gray-400">alone</span></td>
              <SummaryCells s={m} />
            </tr>
          ))}
          <tr className="border-b border-gray-200 dark:border-gray-700 font-semibold">
            <td className={th}>Standalone sum</td>
            <SummaryCells s={st.sum} />
          </tr>
          <tr className="border-b border-gray-200 dark:border-gray-700 font-semibold">
            <td className={th}>Combined account</td>
            <SummaryCells s={rep.combined} />
          </tr>
          <tr className="font-semibold bg-gray-50 dark:bg-gray-900/40">
            <td className={th} title="combined minus standalone sum">Gap (combined − sum)</td>
            <td className={`${th} text-right ${tone(gap?.total_return)}`}>{fmtPct(gap?.total_return)}</td>
            <td className={`${th} text-right ${tone(gap?.annualized_return)}`}>{fmtPct(gap?.annualized_return)}</td>
            <td className={`${th} text-right ${tone(gap?.max_drawdown)}`} title="signed: negative = the combined drawdown is deeper">{fmtPct(gap?.max_drawdown)}</td>
            <td className={`${th} text-right ${tone(gap?.profit)}`}>{fmtMoney(gap?.profit, true)}</td>
            <td className={`${th} text-right`}>—</td>
            <td className={`${th} text-right`}>—</td>
          </tr>
        </tbody>
      </table>
      {st.note && <p className="text-[11px] text-gray-500 dark:text-gray-400 mt-2">{st.note}</p>}
    </div>
  );
}

function Reconciliation({ rep }: { rep: MeReport }) {
  const r = rep.reconciliation;
  if (!r || r.account_pnl == null) return <Empty>The report has no reconciliation.</Empty>;
  const material = residualIsMaterial(r);
  return (
    <div>
      <div className="grid grid-cols-1 md:grid-cols-3 gap-3">
        <Stat label="Account P&L" value={fmtMoney(r.account_pnl, true)} tone={tone(r.account_pnl)} />
        <Stat label="Sum of member P&L" value={fmtMoney(r.sum_member_pnl, true)} tone={tone(r.sum_member_pnl)} />
        <Stat label="Unattributed residual" value={fmtMoney(r.unattributed_pnl_residual, true)} tone={material ? 'text-yellow-600' : undefined} />
      </div>
      {material ? (
        <div className="mt-3 p-3 rounded-lg border border-amber-400 bg-amber-50 dark:bg-amber-900/20 text-sm text-amber-900 dark:text-amber-200">
          <p className="font-semibold flex items-center gap-1"><AlertTriangle className="w-4 h-4" /> Residual {fmtMoney(r.unattributed_pnl_residual, true)}: account P&amp;L is not fully explained by the members' round trips.</p>
          {r.residual_components && Object.keys(r.residual_components).length > 0 && (
            <ul className="mt-1 ml-5 list-disc">
              {Object.entries(r.residual_components).map(([k, v]) => <li key={k}><span className="font-mono">{k}</span>: {fmtMoney(v, true)}</li>)}
            </ul>
          )}
          <p className="mt-1">{r.residual_note}</p>
        </div>
      ) : (
        <p className="text-[11px] text-gray-500 dark:text-gray-400 mt-2">Reconciled: account P&amp;L = sum of member P&amp;L (residual under one cent). {r.residual_note}</p>
      )}
    </div>
  );
}

function Conflicts({ conflicts }: { conflicts: MeConflict[] }) {
  const [f, setF] = useState<ConflictFilter>({ member: '', kind: '', reason: '' });
  const [all, setAll] = useState(false);
  const facets = useMemo(() => conflictFacets(conflicts), [conflicts]);
  const shown = useMemo(() => filterConflicts(conflicts, f), [conflicts, f]);
  if (!conflicts.length) return <Empty>None: no entry was shrunk or refused by shared cash, buying power or another member's reserve.</Empty>;
  const rows = all ? shown : shown.slice(0, CONFLICT_PAGE);
  const sel = (k: keyof ConflictFilter, label: string, opts: string[]) => (
    <label className="text-xs text-gray-500 dark:text-gray-400 flex items-center gap-1">
      {label}
      <select className={selectClass} value={f[k]} onChange={e => setF(x => ({ ...x, [k]: e.target.value }))}>
        <option value="">all</option>
        {opts.map(o => <option key={o} value={o}>{o}</option>)}
      </select>
    </label>
  );
  return (
    <div>
      <div className="flex flex-wrap items-center gap-3 mb-2">
        {sel('member', 'Member', facets.members)}
        {sel('kind', 'Kind', facets.kinds)}
        {sel('reason', 'Reason', facets.reasons)}
        <span className="text-xs text-gray-500 dark:text-gray-400">{shown.length} of {conflicts.length}</span>
      </div>
      {shown.length === 0 ? <Empty>No conflict matches the filter.</Empty> : (
        <div className="overflow-x-auto max-h-[32rem] overflow-y-auto">
          <table className="w-full text-xs">
            <thead className="sticky top-0 bg-white dark:bg-gray-800">
              <tr className="text-left text-gray-500 dark:text-gray-400 border-b border-gray-200 dark:border-gray-700">
                <th className={th}>At</th><th className={th}>Member</th><th className={th}>Kind</th><th className={th}>Stage</th>
                <th className={th}>Symbol</th><th className={th}>Reason</th><th className={`${th} text-right`}>Qty</th>
                <th className={`${th} text-right`}>Wanted</th><th className={th}>Detail</th>
              </tr>
            </thead>
            <tbody className="text-gray-800 dark:text-gray-200">
              {rows.map((c, i) => (
                <tr key={i} className="border-b border-gray-100 dark:border-gray-700/50 align-top">
                  <td className={`${th} font-mono whitespace-nowrap`}>{c.at}</td>
                  <td className={th}>{conflictMember(c)}</td>
                  <td className={th}>{c.kind}</td>
                  <td className={th}>{String(c.stage ?? '—')}</td>
                  <td className={th}>{String(c.symbol ?? '—')}</td>
                  <td className={th}>{String(c.reason ?? '—')}</td>
                  <td className={`${th} text-right`}>{c.quantity == null ? '—' : String(c.quantity)}</td>
                  <td className={`${th} text-right`}>{c.wanted == null ? '—' : String(c.wanted)}</td>
                  <td className={`${th} text-gray-500 dark:text-gray-400 break-all`}>{conflictDetail(c) || '—'}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}
      {!all && shown.length > CONFLICT_PAGE && (
        <button onClick={() => setAll(true)} className="mt-2 text-xs text-blue-600 dark:text-blue-400 hover:underline">
          Showing the first {CONFLICT_PAGE}; show all {shown.length}
        </button>
      )}
      <p className="text-[11px] text-gray-400 mt-2">Columns: {CONFLICT_COLUMNS.join(', ')}; every other field of the record is under Detail.</p>
    </div>
  );
}

function SharedSymbols({ rep }: { rep: MeReport }) {
  const rows = rep.shared_symbols ?? [];
  if (!rows.length) return <Empty>None: no two members held the same symbol at the same time.</Empty>;
  return (
    <div className="overflow-x-auto max-h-80 overflow-y-auto">
      <table className="w-full text-xs">
        <thead className="sticky top-0 bg-white dark:bg-gray-800">
          <tr className="text-left text-gray-500 dark:text-gray-400 border-b border-gray-200 dark:border-gray-700">
            <th className={th}>Symbol</th><th className={th}>Members</th><th className={th}>First overlap</th>
          </tr>
        </thead>
        <tbody className="text-gray-800 dark:text-gray-200">
          {rows.map((s, i) => (
            <tr key={i} className="border-b border-gray-100 dark:border-gray-700/50">
              <td className={`${th} font-medium`}>{s.symbol}</td>
              <td className={th}>{s.members.join(' + ')}</td>
              <td className={`${th} font-mono`}>{s.first_overlap}</td>
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  );
}

function MarginEvents({ rep }: { rep: MeReport }) {
  const rows = rep.margin_events ?? [];
  if (!rows.length) return <Empty>None: no margin-call liquidation, the account was never wiped out.</Empty>;
  return (
    <div className="overflow-x-auto">
      <table className="w-full text-xs">
        <thead>
          <tr className="text-left text-gray-500 dark:text-gray-400 border-b border-gray-200 dark:border-gray-700">
            <th className={th}>At</th><th className={th}>Kind</th><th className={th}>Detail</th>
          </tr>
        </thead>
        <tbody className="text-gray-800 dark:text-gray-200">
          {rows.map((e, i) => {
            const rest = Object.fromEntries(Object.entries(e).filter(([k]) => k !== 'at' && k !== 'kind'));
            return (
              <tr key={i} className="border-b border-gray-100 dark:border-gray-700/50 align-top">
                <td className={`${th} font-mono whitespace-nowrap`}>{e.at ?? '—'}</td>
                <td className={`${th} font-medium text-red-600`}>{e.kind}</td>
                <td className={`${th} break-all`}>{Object.keys(rest).length ? JSON.stringify(rest) : '—'}</td>
              </tr>
            );
          })}
        </tbody>
      </table>
    </div>
  );
}

export default function MultiExpertDetail() {
  const { id } = useParams();
  const runId = Number(id);
  const navigate = useNavigate();
  const [run, setRun] = useState<MeRunDetail | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  // Only the latest request's response is applied, and no poll starts while an action is in flight:
  // a poll answered after Cancel must not put the stale "running" row back.
  const seq = useRef(makeSequencer());
  const acting = useRef(false);

  const load = useCallback(() => {
    if (acting.current) return;
    const req = seq.current.next();
    getMeRun(runId).then(r => { if (seq.current.isLatest(req)) { setRun(r); setError(null); } })
      .catch(e => { if (seq.current.isLatest(req)) setError(e instanceof Error ? e.message : String(e)); });
  }, [runId]);
  useEffect(() => { load(); }, [load]);

  const live = run ? ME_ACTIVE.includes(run.status) : false;
  useEffect(() => {
    if (!live) return;
    const t = setInterval(load, 5000);
    return () => clearInterval(t);
  }, [live, load]);

  const cancel = async () => {
    if (!run || !window.confirm(`Cancel ${run.name}? Its worker process is terminated.`)) return;
    setBusy(true);
    acting.current = true;
    const req = seq.current.next();
    try {
      const r = await cancelMeRun(run.id);
      if (seq.current.isLatest(req)) { setRun(r); setError(null); }
    } catch (e) {
      if (seq.current.isLatest(req)) setError(e instanceof Error ? e.message : String(e));
    } finally { acting.current = false; setBusy(false); }
  };

  const remove = async () => {
    if (!run || !window.confirm(`Delete ${run.name} and its report?`)) return;
    setBusy(true);
    try { await deleteMeRun(run.id); navigate('/multi-expert'); }
    catch (e) { setError(e instanceof Error ? e.message : String(e)); setBusy(false); }
  };

  if (!run) {
    return (
      <div className="p-6">
        <Link to="/multi-expert" className="text-sm text-blue-600 dark:text-blue-400 hover:underline flex items-center gap-1 mb-3">
          <ArrowLeft className="w-4 h-4" /> Multi-expert runs
        </Link>
        {error ? <div className="p-3 bg-red-100 text-red-700 rounded-lg">{error}</div>
          : <div className="flex justify-center py-8"><Loader2 className="w-6 h-6 animate-spin text-blue-500" /></div>}
      </div>
    );
  }
  const rep = run.report;

  return (
    <div className="p-6 space-y-4">
      <div>
        <Link to="/multi-expert" className="text-sm text-blue-600 dark:text-blue-400 hover:underline flex items-center gap-1">
          <ArrowLeft className="w-4 h-4" /> Multi-expert runs
        </Link>
        <div className="flex flex-wrap items-center justify-between gap-3 mt-2">
          <div>
            <h1 className="text-2xl font-bold text-gray-900 dark:text-gray-100 flex items-center gap-3 break-all">
              {run.name} <MeStatusBadge status={run.status} />
              {run.interrupted && <span className="text-xs font-semibold text-amber-700 dark:text-amber-400 border border-amber-500 rounded px-1.5 py-0.5">interrupted</span>}
            </h1>
            <p className="text-sm text-gray-600 dark:text-gray-400 mt-1">
              <span className="font-mono">{run.windowStart ?? '?'} → {run.windowEnd ?? '?'}</span> · initial cash {fmtMoney(run.initialCash)} ·{' '}
              {run.memberCount ?? '?'} member{run.memberCount === 1 ? '' : 's'} · total share {run.totalSharePct == null ? '—' : `${run.totalSharePct.toFixed(1)}%`}
              {run.oversubscribed && <span className="ml-1"><OversubscribedBadge /></span>}
            </p>
            <p className="text-xs text-gray-500 dark:text-gray-400 mt-0.5">
              created {fmtWhen(run.createdAt)} · started {fmtWhen(run.startedAt)} · finished {fmtWhen(run.finishedAt)}
            </p>
          </div>
          <div className="flex flex-wrap items-center gap-2">
            <button onClick={load} title="Refresh" className="p-2 text-gray-600 dark:text-gray-400 hover:bg-gray-100 dark:hover:bg-gray-700 rounded-lg"><RefreshCw className="w-4 h-4" /></button>
            {run.spec && (
              <button className={btn} onClick={() => downloadJson(downloadName(run.name, 'spec'), run.spec)}
                title="The spec as submitted: ba2-test multi-expert run --spec <file> --out report.json reproduces this run">
                <Download className="w-4 h-4" /> Spec JSON
              </button>
            )}
            {rep && (
              <button className={btn} onClick={() => downloadJson(downloadName(run.name, 'report'), rep)}>
                <Download className="w-4 h-4" /> Report JSON
              </button>
            )}
            {run.spec && (
              <button className={btn} onClick={() => navigate(`/multi-expert/new?from=${run.id}`)} title="Open the launch form prefilled with this run's spec">
                <Repeat className="w-4 h-4" /> Re-run with changes
              </button>
            )}
            {run.canCancel && (
              <button disabled={busy} onClick={() => void cancel()}
                className="flex items-center gap-1 px-3 py-1.5 text-sm rounded-lg border border-red-300 text-red-700 dark:text-red-300 hover:bg-red-50 dark:hover:bg-red-900/30 disabled:opacity-40">
                <Square className="w-4 h-4" /> Cancel
              </button>
            )}
            {run.canDelete && (
              <button disabled={busy} onClick={() => void remove()}
                className="flex items-center gap-1 px-3 py-1.5 text-sm rounded-lg border border-red-300 text-red-700 dark:text-red-300 hover:bg-red-50 dark:hover:bg-red-900/30 disabled:opacity-40">
                <Trash2 className="w-4 h-4" /> Delete
              </button>
            )}
          </div>
        </div>
      </div>

      {error && (
        <div className="p-3 bg-red-100 dark:bg-red-900/30 text-red-700 dark:text-red-200 rounded-lg flex items-start gap-2 whitespace-pre-wrap">
          <AlertCircle className="w-4 h-4 mt-0.5 shrink-0" /> <span>{error}</span>
          <button onClick={() => setError(null)} className="ml-auto"><X className="w-4 h-4" /></button>
        </div>
      )}

      {live && (
        <div className={`${card} border-blue-300`}>
          <h2 className={h2}>{run.status === 'pending' ? 'Queued' : 'Running'}</h2>
          {run.interrupted ? (
            <p className="text-sm text-amber-700 dark:text-amber-400 flex items-center gap-1">
              <AlertTriangle className="w-4 h-4" /> Interrupted: the row says {run.status} but its task no longer runs (task {run.taskStatus ?? 'gone'}).
              Cancel it and launch it again.
            </p>
          ) : (
            <p className="text-sm text-gray-700 dark:text-gray-200 flex items-center gap-2">
              <Loader2 className="w-4 h-4 animate-spin text-blue-500" />
              {run.status === 'pending' ? 'Waiting for the multi-expert worker (one run at a time).'
                : `The combined account runs first, then each of the ${run.memberCount ?? '?'} members alone (the standalone sum).`}
              {' '}Refreshes every 5 s.
            </p>
          )}
          <p className="text-[11px] text-gray-400 mt-2">task {run.taskId ?? '—'} · task status {run.taskStatus ?? '—'}</p>
        </div>
      )}

      {run.status === 'failed' && (
        <div className="p-3 bg-red-50 dark:bg-red-900/30 text-red-700 dark:text-red-200 rounded-lg text-sm">
          <p className="font-semibold mb-1">The run failed{run.error?.startsWith('REFUSED:') ? ': the spec was refused when the run resolved its members' : ''}.</p>
          <pre className="text-[11px] whitespace-pre-wrap break-all max-h-[32rem] overflow-y-auto">{run.error ?? 'no error text stored'}</pre>
        </div>
      )}
      {run.status === 'cancelled' && !rep && (
        <div className="p-3 bg-gray-100 dark:bg-gray-800 text-gray-700 dark:text-gray-300 rounded-lg text-sm">Cancelled before it finished: no report.</div>
      )}

      {rep && (
        <>
          <div className={card}>
            <h2 className={h2}>Combined account</h2>
            <Headline rep={rep} />
          </div>
          <div className={card}>
            <h2 className={h2}>Equity: combined vs standalone sum</h2>
            <Charts rep={rep} />
          </div>
          <div className={card}>
            <h2 className={h2}>Members</h2>
            <MembersTable rep={rep} />
          </div>
          <div className={card}>
            <h2 className={h2}>Standalone (each member alone) and the gap</h2>
            <StandaloneTable rep={rep} />
          </div>
          <div className={card}>
            <h2 className={h2}>P&amp;L reconciliation</h2>
            <Reconciliation rep={rep} />
          </div>
          <div className={card}>
            <h2 className={h2}>Conflict log {rep.conflicts?.length ? <span className="text-sm font-normal text-gray-500">({rep.conflicts.length})</span> : null}</h2>
            <Conflicts conflicts={rep.conflicts ?? []} />
          </div>
          <div className="grid grid-cols-1 lg:grid-cols-2 gap-4">
            <div className={card}>
              <h2 className={h2}>Shared symbols</h2>
              <SharedSymbols rep={rep} />
            </div>
            <div className={card}>
              <h2 className={h2}>Margin events</h2>
              <MarginEvents rep={rep} />
            </div>
          </div>
          <div className={card}>
            <h2 className={h2}>Notes</h2>
            {rep.notes?.length ? (
              <ul className="text-sm text-gray-700 dark:text-gray-300 list-disc ml-5 space-y-1">{rep.notes.map((n, i) => <li key={i}>{n}</li>)}</ul>
            ) : <Empty>None.</Empty>}
          </div>
        </>
      )}

      <div className={card}>
        <div className="flex items-center justify-between mb-3">
          <h2 className="text-lg font-semibold text-gray-900 dark:text-gray-100">Spec</h2>
          {run.spec && (
            <button className={btn} onClick={() => downloadJson(downloadName(run.name, 'spec'), run.spec)}>
              <Download className="w-4 h-4" /> Download spec JSON
            </button>
          )}
        </div>
        <p className="text-xs text-gray-500 dark:text-gray-400 mb-2">
          As submitted. Reusable on the CLI: <code>ba2-test multi-expert run --spec {downloadName(run.name, 'spec')} --out report.json</code>
        </p>
        {rep?.spec?.derived_run_keys && Object.keys(rep.spec.derived_run_keys).length > 0 && (
          <div className="mb-2">
            <p className="text-xs text-gray-500 dark:text-gray-400 mb-1">Run keys derived from the stored-row members (not in the spec; every member states the same value):</p>
            <pre className="text-[11px] bg-gray-50 dark:bg-gray-900 rounded p-2 overflow-x-auto text-gray-700 dark:text-gray-300">{JSON.stringify(rep.spec.derived_run_keys, null, 2)}</pre>
          </div>
        )}
        <pre className="text-[11px] bg-gray-50 dark:bg-gray-900 rounded p-2 overflow-x-auto max-h-[32rem] text-gray-700 dark:text-gray-300">{run.spec ? JSON.stringify(run.spec, null, 2) : 'not stored'}</pre>
      </div>
    </div>
  );
}
