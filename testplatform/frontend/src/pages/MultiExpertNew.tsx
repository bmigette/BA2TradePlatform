import { useEffect, useState } from 'react';
import { Link, useNavigate, useSearchParams } from 'react-router-dom';
import { AlertCircle, ArrowLeft, Loader2 } from 'lucide-react';
import { getWfOptions } from '../lib/wfApi';
import { getMeRun } from '../lib/meApi';
import { emptyForm, formFromSpec } from '../lib/multiExpert';
import type { MeForm } from '../lib/multiExpert';
import { MultiExpertForm } from '../components/MultiExpertForm';
import type { SourceChoices } from '../components/MultiExpertForm';

/** /multi-expert/new; `?from=<run id>` prefills the form with that run's spec ("Re-run with changes"). */
export default function MultiExpertNew() {
  const navigate = useNavigate();
  const [params] = useSearchParams();
  const from = params.get('from');
  // undefined: still loading; null: the options endpoint failed (the form falls back to text inputs).
  const [choices, setChoices] = useState<SourceChoices | null | undefined>(undefined);
  const [choicesError, setChoicesError] = useState<string | null>(null);
  const [initial, setInitial] = useState<{ form: MeForm; warnings: string[] } | null>(from ? null : { form: emptyForm(), warnings: [] });
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    // The data sources the walk-forward form offers: the same lists (ESTIMATES_SOURCES, HISTORY_SOURCES).
    getWfOptions().then(o => setChoices({ estimatesSources: o.estimatesSources, historySources: o.historySources }))
      .catch(e => { setChoices(null); setChoicesError(e instanceof Error ? e.message : String(e)); });
  }, []);

  useEffect(() => {
    if (!from) return;
    getMeRun(Number(from)).then(run => {
      if (!run.spec) throw new Error(`run ${from} has no stored spec`);
      const { form, warnings } = formFromSpec(run.spec, `${run.name}-rerun`);
      setInitial({ form, warnings: [`Prefilled from run #${run.id} (${run.name}).`, ...warnings] });
    }).catch(e => setError(`Cannot prefill from run ${from}: ${e instanceof Error ? e.message : String(e)}`));
  }, [from]);

  return (
    <div className="p-6">
      <div className="mb-6">
        <Link to="/multi-expert" className="text-sm text-blue-600 dark:text-blue-400 hover:underline flex items-center gap-1">
          <ArrowLeft className="w-4 h-4" /> Multi-expert runs
        </Link>
        <h1 className="text-3xl font-bold text-gray-900 dark:text-gray-100 mt-2">New multi-expert run</h1>
        <p className="text-gray-600 dark:text-gray-400 mt-1">
          Several experts trade ONE backtest account with their share, reserve and priority, competing for the same cash and
          buying power; each member also runs alone for the standalone sum. Same spec and report as{' '}
          <code>ba2-test multi-expert run --spec</code> (docs/MULTI-EXPERT-BACKTEST.md).
        </p>
      </div>
      {error && (
        <div className="mb-4 p-3 bg-red-100 text-red-700 rounded-lg flex items-center gap-2">
          <AlertCircle className="w-4 h-4" /> {error}
        </div>
      )}
      {choicesError && (
        <div className="mb-4 p-3 bg-amber-50 text-amber-800 rounded-lg text-sm">
          The data-source lists could not be loaded ({choicesError}); type the sources instead.
        </div>
      )}
      {(!initial || choices === undefined) && !error && <div className="flex justify-center py-8"><Loader2 className="w-6 h-6 animate-spin text-blue-500" /></div>}
      {initial && choices !== undefined && (
        <MultiExpertForm key={from ?? 'new'} initial={initial.form} initialWarnings={initial.warnings} choices={choices}
          onCreated={run => navigate(`/multi-expert/${run.id}`)} />
      )}
    </div>
  );
}
