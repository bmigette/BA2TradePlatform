"""Close Position confirmation: the entry price AND the current price with the open P/L.

The dialog used to print only ``SYMBOL: +qty @ $open_price``, which reads as "will close at that
price" while the close actually goes out at the market (prod 2026-12-21: CLF shown "@ $10.44",
market $11.9). The current price is the one the Live Trades row shows (``held_position_prices``:
the broker's position price, else the account feed) and the P/L is ``TransactionHelper.calculate_pnl``,
so the dialog and the row always agree.
"""
from typing import List, Optional

from nicegui import background_tasks, run, ui

from ...core.TransactionHelper import TransactionHelper
from ...core.types import OrderDirection
from ...core.utils import get_account_instance_from_transaction
from ...logger import logger
from .position_prices import held_position_prices

UNAVAILABLE = 'Now: price unavailable'


def close_summary_lines(txn, current_price: Optional[float]) -> List[str]:
    """Text lines describing *txn* for the close confirmation (pure: no I/O)."""
    direction = 'long' if txn.side == OrderDirection.BUY else 'short'
    lines = [f'{txn.symbol}: {abs(txn.quantity):g} {direction}']
    if txn.open_price:
        lines.append(f'Entry ${txn.open_price:.2f}')
    pnl = TransactionHelper.calculate_pnl(txn, current_price) if current_price else None
    if pnl is None:
        lines.append(UNAVAILABLE if not current_price else f'Now ${current_price:.2f}')
    else:
        sign = '+' if pnl['amount'] >= 0 else '-'
        lines.append(f"Now ${current_price:.2f} · P/L {sign}${abs(pnl['amount']):.2f} "
                     f"({pnl['percent']:+.1f}%)")
    return lines


def fetch_current_price(transaction_id: int, symbol: str) -> Optional[float]:
    """The display price of *symbol* for the transaction's account; None when there is none."""
    account = get_account_instance_from_transaction(transaction_id)
    if account is None:
        return None
    return held_position_prices(account, account.id, [symbol]).get(symbol)


def render_close_summary(txn) -> None:
    """Render the summary inside the current dialog; the price is read off the UI loop."""
    for line in close_summary_lines(txn, None)[:-1]:      # symbol/side and entry: known up front
        ui.label(line).classes('text-sm font-bold')
    now_label = ui.label('Now: loading price…').classes('text-sm font-bold mb-4')

    async def fill() -> None:
        try:
            price = await run.io_bound(fetch_current_price, txn.id, txn.symbol)
        except Exception as e:  # noqa: BLE001 -- the confirmation must still open; the price is shown as unavailable
            logger.warning(f"Close dialog: current price for {txn.symbol} (txn {txn.id}) failed: {e}",
                           exc_info=True)
            price = None
        now_label.set_text(close_summary_lines(txn, price)[-1])

    background_tasks.create(fill(), name=f'close-dialog-price-{txn.id}')
