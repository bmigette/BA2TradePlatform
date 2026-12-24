"""Pure view model + stylesheet of the Overview "Broker balances" widget.

ONE DOM, TWO LAYOUTS, chosen by CSS alone (no viewport probe, no second copy of the
rows). Each table row is a ``.bb-row`` with ``display: contents`` holding three cells,
so the cells sit directly in the ``.bb-table`` grid:

* desktop / tablet (> 639px): three columns -- Field | Amount | Meaning;
* phone (<= 639px, the app's breakpoint, ``responsive.PHONE_MAX_WIDTH_PX``): two
  columns -- Field | Amount on one line -- and the Meaning cell spans both columns as a
  smaller grey line underneath. The "Meaning" header cell is hidden.

NO HORIZONTAL SCROLL at 375px: every flexible column is ``minmax(0, ...)`` (a grid
track's default minimum is its content's width, which is what makes a grid overflow),
the raw broker names (``intraday-equities-cash-amount`` has no break point) wrap with
``overflow-wrap: anywhere``, and only the amount -- at most ~12 characters -- is kept on
one line. The cards sit in an ``auto-fit`` grid whose minimum is ``min(100%, 30rem)``, so
a phone gets one full-width card and a desktop two or more side by side.
"""
from dataclasses import dataclass
from typing import List, Optional, Tuple

from ...modules.accounts.broker_balances import BrokerBalanceRow, format_usd
from .responsive import phone_media

#: The amount cell when the broker gave no usable value. Not '$0.00': a zero is a claim.
MISSING_AMOUNT_TEXT = '—'

HEADERS = ('Field', 'Amount (USD)', 'Meaning')

BROKER_BALANCES_CSS = '''
.bb-cards { display: grid; width: 100%; gap: 1rem;
    grid-template-columns: repeat(auto-fit, minmax(min(100%, 30rem), 1fr)); }
.bb-cards > * { min-width: 0; }
.bb-table { display: grid; width: 100%; column-gap: 0.75rem;
    grid-template-columns: minmax(0, 1.1fr) auto minmax(0, 1.6fr); }
.bb-row { display: contents; }
.bb-cell { min-width: 0; padding: 0.3rem 0; border-bottom: 1px solid rgba(128, 128, 128, 0.25); }
.bb-head .bb-cell { font-size: 0.72rem; font-weight: 600; text-transform: uppercase; opacity: 0.7; }
.bb-label { font-size: 0.85rem; overflow-wrap: anywhere; }
.bb-raw { font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace; font-size: 0.7rem;
    opacity: 0.6; overflow-wrap: anywhere; }
.bb-amount { text-align: right; white-space: nowrap; font-variant-numeric: tabular-nums;
    font-size: 0.85rem; font-weight: 600; }
.bb-neg { color: #ef4444; }
.bb-meaning { font-size: 0.78rem; opacity: 0.75; overflow-wrap: anywhere; }
.bb-problem { font-style: italic; color: #f59e0b; }
.bb-error { overflow-wrap: anywhere; }
''' + phone_media('''
    .bb-table { grid-template-columns: minmax(0, 1fr) auto; column-gap: 0.5rem; }
    .bb-head .bb-col-meaning { display: none; }
    .bb-row .bb-cell.bb-field, .bb-row .bb-cell.bb-amount { border-bottom: none; padding-bottom: 0; }
    .bb-row .bb-cell.bb-meaning { grid-column: 1 / -1; padding-top: 0.1rem; }
''')


@dataclass(frozen=True)
class BalanceRowView:
    label: str
    raw_field: str
    amount_text: str
    negative: bool
    meaning: str
    problem: Optional[str]


def amount_cell(amount: Optional[float]) -> Tuple[str, bool]:
    """``(text, negative)`` of an amount cell: 2 dp USD, '—' when unknown."""
    if amount is None:
        return MISSING_AMOUNT_TEXT, False
    text = format_usd(amount)
    return text, text.startswith('-')


def row_views(rows) -> List[BalanceRowView]:
    views = []
    for row in rows:
        if not isinstance(row, BrokerBalanceRow):
            raise TypeError(f'broker balance row expected, got {type(row).__name__}')
        text, negative = amount_cell(row.amount)
        views.append(BalanceRowView(row.label, row.raw_field, text, negative, row.meaning, row.problem))
    return views
