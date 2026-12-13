// Multi-expert backtest API (/api/multi-expert). Backend: testplatform/backend/app/api/multi_expert.py.
// The router's own fields are camelCase; `spec` and `report` are passed through unchanged (snake_case:
// the spec `ba2-test multi-expert run --spec` reads, the report `assemble_report` returns). User doc:
// docs/MULTI-EXPERT-BACKTEST.md.
import { API_BASE } from './config';
import { errorText } from './apiError';

async function send<T>(method: 'GET' | 'POST' | 'DELETE', path: string, body?: unknown): Promise<T> {
  const r = await fetch(`${API_BASE}${path}`, {
    method,
    headers: body === undefined ? undefined : { 'Content-Type': 'application/json' },
    body: body === undefined ? undefined : JSON.stringify(body),
  });
  if (!r.ok) throw new Error(await errorText(r));
  return r.json();
}

export type MeStatus = 'pending' | 'running' | 'completed' | 'failed' | 'cancelled';

// ------------------------------------------------------------------ spec (snake_case, as the CLI reads it)

export type MeSource =
  | { live: { db: string; instance_id: number } }
  | { backtest: { id: number } };

export interface MeSpecMember {
  label?: string;
  source: MeSource;
  virtual_equity_pct: number;
  overalloc_min_res_pct: number;
  priority: number;
}

export interface MeSpec {
  start: string;
  end: string;
  initial_cash: number;
  margin_factor: number;
  run: Record<string, unknown>;
  members: MeSpecMember[];
}

// ------------------------------------------------------------------ report (assemble_report, snake_case)

export interface MeCurvePoint { date: string; equity: number; }
export interface MeDrawdownPoint { date: string; drawdown: number; }

/** One run's headline figures (`annualized_return` is the CAR; percent units; profit in $). */
export interface MeSummary {
  total_return: number;
  max_drawdown: number;
  annualized_return: number;
  profit: number;
  final_equity: number;
  total_trades: number;
}

export interface MeReportMember {
  instance_id: number;
  label: string;
  class: string;
  source: MeSource;
  notes: string[];
  pnl: number;
  trades: number;
  avg_capital_in_use: number | null;
  peak_capital_in_use: number | null;
  virtual_equity_pct: number;
  overalloc_min_res_pct: number;
  priority: number;
}

/** One conflict-log entry: `at`, `kind`, `instance_id`, `member` always; the rest depends on the kind
 * (symbol, quantity, wanted, stage, reason, own_room, available, cash, reserved_by_others, ...). */
export interface MeConflict {
  at: string;
  kind: string;
  instance_id: number | null;
  member: string | null;
  [key: string]: unknown;
}

export interface MeSharedSymbol {
  symbol: string;
  members: string[];
  instance_ids: number[];
  first_overlap: string;
}

export interface MeMarginEvent {
  kind: string;
  at?: string | null;
  reason?: string | null;
  [key: string]: unknown;
}

export interface MeReconciliation {
  account_pnl: number;
  sum_member_pnl: number;
  unattributed_pnl_residual: number;
  residual_components: Record<string, number>;
  residual_note: string;
}

export interface MeReport {
  spec: {
    start: string;
    end: string;
    initial_cash: number;
    margin_factor: number;
    total_share_pct: number;
    oversubscribed: boolean;
    derived_run_keys: Record<string, unknown>;
    members: (MeSpecMember & { instance_id: number; label: string })[];
  };
  combined: MeSummary & { equity_curve: MeCurvePoint[]; drawdown_curve: MeDrawdownPoint[] };
  members: MeReportMember[];
  conflicts: MeConflict[];
  shared_symbols: MeSharedSymbol[];
  margin_events: MeMarginEvent[];
  reconciliation: MeReconciliation;
  standalone: {
    members: (MeSummary & { instance_id: number; label: string })[];
    sum: MeSummary & { equity_curve: MeCurvePoint[] };
    gap: Pick<MeSummary, 'total_return' | 'profit' | 'max_drawdown' | 'annualized_return'>;
    note: string;
  };
  notes: string[];
}

// ------------------------------------------------------------------ runs (camelCase router fields)

export interface MeRunLight {
  id: number;
  name: string;
  status: MeStatus;
  windowStart: string | null;
  windowEnd: string | null;
  initialCash: number | null;
  memberCount: number | null;
  memberLabels: string[] | null;
  totalSharePct: number | null;
  oversubscribed: boolean | null;
  // Headline figures: null until the run completed.
  totalReturn: number | null;
  maxDrawdown: number | null;
  annualizedReturn: number | null;
  profit: number | null;
  finalEquity: number | null;
  totalTrades: number | null;
  gapTotalReturn: number | null;
  gapProfit: number | null;
  gapMaxDrawdown: number | null;
  gapAnnualizedReturn: number | null;
  /** The error's first line (the detail carries the full text). */
  errorSummary: string | null;
  taskId: string | null;
  createdAt: string | null;
  startedAt: string | null;
  finishedAt: string | null;
}

export interface MeRunDetail extends MeRunLight {
  error: string | null;
  taskStatus: string | null;
  /** pending/running but no task will ever finish it (worker died, server restarted under it). */
  interrupted: boolean;
  canCancel: boolean;
  canDelete: boolean;
  spec: MeSpec | null;
  report: MeReport | null;
}

// ------------------------------------------------------------------ live trade DBs

export interface MeLiveInstance {
  id: number;
  alias: string | null;
  expertClass: string;
  enabled: boolean;
  accountId: number | null;
  accountName: string | null;
  accountProvider: string | null;
  /** null: the live value is NULL or not a number (the instance is then not backtestable; see refusal). */
  priority: number | null;
  /** null: the live value is NULL or not a number (the instance is then not backtestable; see refusal). */
  virtualEquityPct: number | null;
  overallocMinResPct: number;
  /** False: no reserve stored; live reads it as 0. */
  overallocMinResPctStored: boolean;
  /** The class only; the run's resolver refuses the rest (universe method, rulesets, entries off, ...). */
  backtestable: boolean;
  refusal: string | null;
}

export interface MeLiveDb { label: string; path: string; }

export const listMeRuns = () => send<{ runs: MeRunLight[] }>('GET', '/multi-expert/runs').then(r => r.runs);
export const getMeRun = (id: number) => send<MeRunDetail>('GET', `/multi-expert/runs/${id}`);
export const createMeRun = (name: string, spec: MeSpec) => send<MeRunDetail>('POST', '/multi-expert/runs', { name, spec });
export const cancelMeRun = (id: number) => send<MeRunDetail>('POST', `/multi-expert/runs/${id}/cancel`);
export const deleteMeRun = (id: number) => send<{ deleted: number }>('DELETE', `/multi-expert/runs/${id}`);
export const listLiveDbs = () => send<{ dbs: MeLiveDb[]; missing: MeLiveDb[] }>('GET', '/multi-expert/live-dbs');
export const listLiveInstances = (db: string) =>
  send<{ db: string; instances: MeLiveInstance[] }>('GET', `/multi-expert/live-instances?db=${encodeURIComponent(db)}`);
