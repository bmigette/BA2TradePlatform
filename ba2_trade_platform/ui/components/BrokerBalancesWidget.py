"""Overview widget: the broker's own money fields, one card per account, read live.

Each card loads on its own task (``run.io_bound``), so one slow or failing broker
never hides the others. Read-only: no orders, no DB writes. The broker account number
is never shown (cards are titled with the platform's account name) and error text
arrives redacted from ``broker_balances.fetch_broker_balances``.

The stylesheet is installed by ``install_css()``, which the Overview calls
SYNCHRONOUSLY before anything awaits: NiceGUI drops CSS added after a page's first
await (see ``portfolio_allocation._install_page_styles``).
"""
import asyncio
from datetime import datetime

from nicegui import run, ui

from ...core.db import get_all_instances
from ...core.models import AccountDefinition
from ...log_redaction import redact_text
from ...logger import logger
from ...modules.accounts.broker_balances import BrokerBalancesResult, fetch_broker_balances
from ..account_filter_context import get_selected_account_id
from ..utils.broker_balances_view import BROKER_BALANCES_CSS, HEADERS, row_views
from ..utils.responsive import CssOnce
from .refresh_button import refresh_button

_CSS_ONCE = CssOnce()


def install_css() -> None:
    _CSS_ONCE.add(ui.context.client, 'broker-balances', BROKER_BALANCES_CSS, ui.add_css)


class BrokerBalancesWidget:
    """Full-width section: title, Refresh, and a responsive grid of per-account cards."""

    def __init__(self):
        self._tasks: set = set()     # strong refs: the loop keeps only weak ones to a bare create_task
        install_css()
        with ui.column().classes('w-full gap-2'):
            with ui.row().classes('w-full items-center justify-between'):
                ui.label('🏦 Broker balances').classes('text-h6')
                refresh_button(self.refresh, dense=True,
                               tooltip='Re-read every account live from its broker')
            self.cards = ui.element('div').classes('bb-cards')
        self.refresh()

    def refresh(self) -> None:
        if any(not t.done() for t in self._tasks):
            ui.notify('Broker balances are still loading', type='info')
            return
        self.cards.clear()
        selected_account_id = get_selected_account_id()
        accounts = sorted(get_all_instances(AccountDefinition), key=lambda a: a.id)
        if selected_account_id is not None:
            accounts = [a for a in accounts if a.id == selected_account_id]
        with self.cards:
            if not accounts:
                ui.label('No accounts configured').classes('text-sm text-gray-500')
                return
            for account in accounts:
                with ui.card().classes('w-full'):
                    with ui.row().classes('w-full items-center justify-between'):
                        ui.label(account.name).classes('text-subtitle1 font-bold')
                        ui.badge(account.provider).props('outline')
                    loading_label = ui.label(f'🔄 Reading balances from {account.provider}...') \
                        .classes('text-sm text-gray-500')
                    body = ui.element('div').classes('w-full')
                task = asyncio.create_task(self._load_card(account.id, account.name, account.provider,
                                                           loading_label, body))
                self._tasks.add(task)
                task.add_done_callback(self._tasks.discard)

    async def _load_card(self, account_id, name, provider, loading_label, body) -> None:
        try:
            result = await run.io_bound(fetch_broker_balances, account_id, name, provider)
        except Exception as e:  # the worker itself failed (shutdown, cancelled): say so on the card
            text = redact_text(f'{type(e).__name__}: {e}')
            logger.error(f'[Account {account_id}] broker balances task failed: {text}')
            result = BrokerBalancesResult(account_id, name, provider, error=text)
        if loading_label.is_deleted or body.is_deleted:  # the page was left meanwhile
            return
        try:
            loading_label.delete()
            with body:
                self._render_body(result)
        except Exception as e:  # the client went away mid-render, or a bad row: never an unretrieved task error
            logger.error(f'[Account {account_id}] broker balances card could not render: '
                         f'{redact_text(f"{type(e).__name__}: {e}")}')

    @staticmethod
    def _render_body(result: BrokerBalancesResult) -> None:
        if result.error is not None:
            ui.label(f'Could not read balances from {result.provider}: {result.error}') \
                .classes('text-sm text-red-600 bb-error')
            return
        if result.unsupported is not None:
            ui.label(f'Not supported: {result.unsupported}').classes('text-sm text-orange-600 bb-error')
            return
        with ui.element('div').classes('bb-table'):
            with ui.element('div').classes('bb-row bb-head'):
                ui.label(HEADERS[0]).classes('bb-cell bb-field')
                ui.label(HEADERS[1]).classes('bb-cell bb-amount')
                ui.label(HEADERS[2]).classes('bb-cell bb-meaning bb-col-meaning')
            for view in row_views(result.rows):
                with ui.element('div').classes('bb-row'):
                    with ui.element('div').classes('bb-cell bb-field'):
                        ui.label(view.label).classes('bb-label')
                        ui.label(view.raw_field).classes('bb-raw')
                    ui.label(view.amount_text).classes(
                        'bb-cell bb-amount' + (' bb-neg' if view.negative else ''))
                    with ui.element('div').classes('bb-cell bb-meaning'):
                        ui.label(view.meaning)
                        if view.problem is not None:
                            ui.label(view.problem).classes('bb-problem')
        ui.label(f'Read live from {result.provider} at {datetime.now():%H:%M:%S}') \
            .classes('text-xs text-gray-500 mt-1')
