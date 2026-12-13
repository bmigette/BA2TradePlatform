import { useCallback, useEffect, useState } from 'react';
import { Link, useNavigate } from 'react-router-dom';
import { AlertCircle, Layers, Loader2, Plus, RefreshCw, X } from 'lucide-react';
import { listMeRuns } from '../lib/meApi';
import type { MeRunLight } from '../lib/meApi';
import { fmtDd, fmtPct } from '../lib/walkForward';
import { ME_ACTIVE, fmtMoney } from '../lib/multiExpert';
import { MeStatusBadge, OversubscribedBadge } from '../components/MeStatusBadge';

function fmtWhen(iso: string | null): string {
  if (!iso) return '—';
  const t = Date.parse(iso);
  return Number.isFinite(t) ? new Date(t).toLocaleString(undefined, { month: 'short', day: 'numeric', hour: '2-digit', minute: '2-digit' }) : '—';
}

const tone = (v: number | null) => (v == null ? '' : v >= 0 ? 'text-green-600' : 'text-red-600');

/** Multi-expert runs: several experts replayed on ONE backtest account (docs/MULTI-EXPERT-BACKTEST.md). */
export default function MultiExpert() {
  const navigate = useNavigate();
  const [runs, setRuns] = useState<MeRunLight[] | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [filter, setFilter] = useState('');

  const load = useCallback(() => {
    listMeRuns().then(r => { setRuns(r); setError(null); })
      .catch(e => setError(e instanceof Error ? e.message : String(e)));
  }, []);

  useEffect(() => { load(); }, [load]);
  const live = (runs ?? []).some(r => ME_ACTIVE.includes(r.status));
  useEffect(() => {
    if (!live) return;
    const t = setInterval(load, 10000);
    return () => clearInterval(t);
  }, [live, load]);

  const q = filter.trim().toLowerCase();
  const shown = (runs ?? []).filter(r => !q || [r.name, r.status, ...(r.memberLabels ?? [])]
    .some(v => (v ?? '').toLowerCase().includes(q)));

  return (
    <div className="p-6">
      <div className="flex justify-between items-center mb-6">
        <div>
          <h1 className="text-3xl font-bold text-gray-900 dark:text-gray-100">Multi-expert</h1>
          <p className="text-gray-600 dark:text-gray-400 mt-1">
            Replay a deployment: several experts trade one backtest account with their live share, reserve and priority,
            compared with the sum of each member run alone.
          </p>
        </div>
        <button onClick={() => navigate('/multi-expert/new')}
          className="flex items-center gap-2 px-4 py-2 text-sm rounded-lg bg-blue-600 text-white hover:bg-blue-700">
          <Plus className="w-4 h-4" /> New multi-expert run
        </button>
      </div>

      {error && (
        <div className="mb-4 p-3 bg-red-100 text-red-700 rounded-lg flex items-center gap-2">
          <AlertCircle className="w-4 h-4" /> {error}
          <button onClick={() => setError(null)} className="ml-auto"><X className="w-4 h-4" /></button>
        </div>
      )}

      <div className="bg-white dark:bg-gray-800 rounded-lg shadow-sm border border-gray-200 dark:border-gray-700">
        <div className="p-4 border-b border-gray-200 dark:border-gray-700 flex items-center justify-between">
          <div className="flex items-center gap-2">
            <Layers className="w-5 h-5 text-blue-500" />
            <h2 className="text-lg font-semibold text-gray-900 dark:text-gray-100">Runs</h2>
            <span className="text-sm text-gray-500 dark:text-gray-400">({shown.length})</span>
          </div>
          <div className="flex items-center gap-2">
            <input value={filter} onChange={e => setFilter(e.target.value)} placeholder="Filter runs..."
              className="px-3 py-1.5 text-sm border border-gray-300 dark:border-gray-600 rounded-lg bg-white dark:bg-gray-700 text-gray-900 dark:text-gray-100 w-56" />
            <button onClick={load} title="Refresh" className="p-2 text-gray-600 dark:text-gray-400 hover:bg-gray-100 dark:hover:bg-gray-700 rounded-lg">
              <RefreshCw className="w-4 h-4" />
            </button>
          </div>
        </div>
        <div className="p-4 overflow-x-auto">
          {runs === null ? (
            error ? null : <div className="flex justify-center py-8"><Loader2 className="w-6 h-6 animate-spin text-blue-500" /></div>
          ) : shown.length === 0 ? (
            <p className="text-center text-gray-500 dark:text-gray-400 py-8">
              {runs.length ? 'No run matches the filter' : 'No multi-expert runs yet. Create one, or run ba2-test multi-expert run --spec on the CLI.'}
            </p>
          ) : (
            <table className="w-full text-sm">
              <thead>
                <tr className="text-left text-xs text-gray-500 dark:text-gray-400 border-b border-gray-200 dark:border-gray-700">
                  <th className="py-2 pr-3">Name</th>
                  <th className="py-2 pr-3">Status</th>
                  <th className="py-2 pr-3">Window</th>
                  <th className="py-2 pr-3">Members</th>
                  <th className="py-2 pr-3 text-right">Total share</th>
                  <th className="py-2 pr-3 text-right">CAR</th>
                  <th className="py-2 pr-3 text-right">Max DD</th>
                  <th className="py-2 pr-3 text-right">Profit</th>
                  <th className="py-2 pr-3 text-right" title="combined minus the standalone sum">Gap vs sum (return / profit)</th>
                  <th className="py-2 pr-3">Created</th>
                </tr>
              </thead>
              <tbody>
                {shown.map(r => (
                  <tr key={r.id} className="border-b border-gray-100 dark:border-gray-700/50 hover:bg-gray-50 dark:hover:bg-gray-700/40 text-gray-800 dark:text-gray-200">
                    <td className="py-2 pr-3"><Link to={`/multi-expert/${r.id}`} className="text-blue-600 dark:text-blue-400 hover:underline font-medium break-all">{r.name}</Link></td>
                    <td className="py-2 pr-3">
                      <MeStatusBadge status={r.status} />
                      {r.status === 'failed' && r.errorSummary && <span className="block text-[11px] text-red-600 max-w-xs truncate" title={r.errorSummary}>{r.errorSummary}</span>}
                    </td>
                    <td className="py-2 pr-3 font-mono text-xs whitespace-nowrap">{r.windowStart ?? '?'} → {r.windowEnd ?? '?'}</td>
                    <td className="py-2 pr-3 text-xs" title={(r.memberLabels ?? []).join('\n')}>
                      {r.memberCount ?? '—'}{r.memberLabels?.length ? <span className="text-gray-500 dark:text-gray-400">: {r.memberLabels.join(', ')}</span> : null}
                    </td>
                    <td className="py-2 pr-3 text-right whitespace-nowrap">
                      {r.totalSharePct == null ? '—' : `${r.totalSharePct.toFixed(1)}%`}
                      {r.oversubscribed && <span className="ml-1"><OversubscribedBadge /></span>}
                    </td>
                    <td className={`py-2 pr-3 text-right ${tone(r.annualizedReturn)}`}>{fmtPct(r.annualizedReturn)}</td>
                    <td className="py-2 pr-3 text-right">{fmtDd(r.maxDrawdown)}</td>
                    <td className={`py-2 pr-3 text-right ${tone(r.profit)}`}>{fmtMoney(r.profit, true)}</td>
                    <td className={`py-2 pr-3 text-right whitespace-nowrap ${tone(r.gapTotalReturn)}`}>
                      {r.gapTotalReturn == null ? '—' : <>{fmtPct(r.gapTotalReturn)} / {fmtMoney(r.gapProfit, true)}</>}
                    </td>
                    <td className="py-2 pr-3 text-xs text-gray-500 dark:text-gray-400">{fmtWhen(r.createdAt)}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          )}
        </div>
      </div>
    </div>
  );
}
