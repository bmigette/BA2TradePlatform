import type { MeStatus } from '../lib/meApi';
import { ME_STATUS_STYLES } from '../lib/multiExpert';

/** Status pill of a multi-expert run (solid colours, as the walk-forward and optimization tables). */
export function MeStatusBadge({ status }: { status: MeStatus }) {
  return (
    <span className={`inline-block px-2 py-0.5 text-xs font-semibold rounded-full border ${ME_STATUS_STYLES[status] ?? 'bg-slate-500 text-white'}`}>
      {status}
    </span>
  );
}

/** "oversubscribed" pill: the members' shares total more than 100 % (the reserves bind). */
export function OversubscribedBadge() {
  return (
    <span className="inline-block px-1.5 py-0.5 text-[10px] font-semibold rounded border border-amber-500 text-amber-700 dark:text-amber-300"
      title="The members' shares total more than 100%: they compete for the same cash, and the reserves bind.">
      oversubscribed
    </span>
  );
}
