"""Broker-native money fields for the Overview "Broker balances" widget.

WHAT THIS IS. Every adapter already reduces its broker's balance payload to the
platform's ``AccountSnapshot`` (cash / equity / buying power). That reduction is
right for sizing and wrong for a human checking the account: it drops the broker's
own vocabulary (TastyTrade's ``cash-settle-balance`` vs ``cash-balance``, Alpaca's
``regt_buying_power`` vs ``buying_power``) and with it the difference between the
figures. This module keeps the broker's RAW field names and values, in a fixed order
per broker, each with a one-line meaning.

LIVE-ONLY, IN-TREE ON PURPOSE. The widget reads the broker live (never the DB), and
the adapters are live-only code, so this lives beside them -- not in ``ba2_common``.
The adapters expose it as ``get_broker_balances()``; it is NOT on ``AccountInterface``
(a package change for a UI read), so an adapter without it is reported by the widget
as "not supported" rather than guessed at.

NEVER A DEFAULT. A field the broker did not return is a row with ``amount=None`` and a
``problem`` saying so -- shown as "—", never "$0.00" (a zero is a measurement). A
failed fetch raises ``BrokerBalancesError`` carrying a REDACTED reason; the card shows
it in red.

NEVER AN ACCOUNT NUMBER OR A CREDENTIAL. Error text is passed through
``redact_error_text``: the exact values of the account's credential settings and its
broker account number are replaced, then the process-wide pattern redaction
(``log_redaction.redact_text``) runs over the rest.
"""
from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from typing import Any, Callable, Iterable, Mapping, Optional, Sequence, Tuple

from ...log_redaction import REDACTED, redact_text
from ...logger import logger
from ...ui.utils.secret_mask import is_secret_setting


#: ``problem`` text of a row whose field the broker's reply did not contain.
NOT_RETURNED = 'not returned by the broker'


@dataclass(frozen=True)
class BalanceField:
    """One broker field the widget lists: its raw name, a human label, what it means."""
    raw_field: str
    label: str
    meaning: str


@dataclass(frozen=True)
class BrokerBalanceRow:
    """One row of a card. ``amount`` is USD, signed as the broker means it; ``None`` when
    the broker gave no usable value, and then ``problem`` says why."""
    raw_field: str
    label: str
    amount: Optional[float]
    meaning: str
    problem: Optional[str] = None


class BrokerBalancesError(RuntimeError):
    """The broker balances could not be read. ``str()`` is already redacted."""


# ---------------------------------------------------------------------------
# Field catalogues, in display order: cash / settled first, then margin & debit,
# pending items and fees, buying powers, and account value last.
# ---------------------------------------------------------------------------

#: TastyTrade ``GET /accounts/{n}/balances/USD`` keys (dasherized, as the API sends them).
TASTYTRADE_FIELDS: Tuple[BalanceField, ...] = (
    BalanceField('cash-settle-balance', 'Cash Settle Balance',
                 'Settled cash balance'),
    BalanceField('cash-available-to-withdraw', 'Available to Withdraw',
                 'Settled cash that can leave the account now (after holds such as pending margin interest)'),
    BalanceField('total-settle-balance', 'Margin / Total Settle Balance',
                 'Settled balance including margin; negative = settled margin debit'),
    BalanceField('intraday-equities-cash-amount', "Today's Intraday Equities Cash",
                 "Today's unsettled cash from equity trades; negative = debit"),
    BalanceField('cash-balance', 'Total Cash Balance',
                 "Settled balance plus today's intraday cash; negative = margin loan"),
    BalanceField('pending-cash', 'Pending Cash',
                 'Pending transfers or cash movements'),
    BalanceField('pending-margin-interest', 'Pending Margin Interest',
                 'Accrued margin interest not yet charged'),
    BalanceField('equity-buying-power', 'Equity Buying Power',
                 'Available buying power for stocks/ETFs'),
    BalanceField('derivative-buying-power', 'Derivative Buying Power',
                 'Available buying power for options'),
    BalanceField('net-liquidating-value', 'Net Liquidating Value',
                 'Total account equity (holdings + cash)'),
)

#: TastyTrade fields whose sign the API carries in a separate ``<field>-effect`` key
#: ("Debit" = negative). The SAME list the SDK's own ``AccountBalance`` validator uses
#: (``set_sign_for(data, ["pending_cash", "buying_power_adjustment"])``); every other
#: balance field arrives already signed, which is how the adapter has always read
#: ``cash_balance`` (``get_account_snapshot``).
TASTYTRADE_EFFECT_SIGNED = ('pending-cash', 'buying-power-adjustment')

#: Alpaca ``TradeAccount`` attributes (``GET /v2/account``). Money fields are strings.
ALPACA_FIELDS: Tuple[BalanceField, ...] = (
    BalanceField('cash', 'Cash',
                 'Cash balance, settled and unsettled; negative = margin loan from Alpaca'),
    BalanceField('long_market_value', 'Long Market Value',
                 'Market value of all long positions (stocks and options)'),
    BalanceField('short_market_value', 'Short Market Value',
                 'Market value of short positions (negative while shorts are held)'),
    BalanceField('initial_margin', 'Initial Margin',
                 'Reg-T initial margin requirement of the current positions'),
    BalanceField('maintenance_margin', 'Maintenance Margin',
                 'Maintenance requirement; equity below it triggers a margin call'),
    BalanceField('pending_transfer_in', 'Pending Transfer In',
                 'Deposits on the way in, not yet in cash'),
    BalanceField('pending_transfer_out', 'Pending Transfer Out',
                 'Withdrawals on the way out, not yet taken from cash'),
    BalanceField('accrued_fees', 'Accrued Fees',
                 'Fees accrued but not yet charged to cash (e.g. margin interest)'),
    BalanceField('regt_buying_power', 'Reg-T Buying Power',
                 'Reg-T buying power: 2x overnight margin; what Alpaca checks for new stock orders '
                 '(the platform\'s BP)'),
    BalanceField('buying_power', 'Effective Buying Power',
                 "Alpaca's dashboard buying power; intraday figure that can exceed what may be held overnight"),
    BalanceField('daytrading_buying_power', 'Day-trading Buying Power',
                 'Intraday buying power; positions bought with it must be closed the same day'),
    BalanceField('non_marginable_buying_power', 'Non-marginable Buying Power',
                 'Cash for securities Alpaca does not lend on (no margin used)'),
    BalanceField('options_buying_power', 'Options Buying Power',
                 'Buying power for option orders (premiums and spread / cash-secured-put collateral)'),
    BalanceField('last_equity', 'Last Equity',
                 "Equity at the previous trading day's close"),
    BalanceField('equity', 'Equity',
                 'Total account value: cash + long market value + short market value'),
)

#: IBKR account-value tags (``reqAccountUpdates`` / ``reqAccountSummary``), USD.
IBKR_FIELDS: Tuple[BalanceField, ...] = (
    BalanceField('SettledCash', 'Settled Cash',
                 'Cash that has settled'),
    BalanceField('TotalCashValue', 'Total Cash Value',
                 'Cash including unsettled trades; negative = margin loan'),
    BalanceField('AccruedCash', 'Accrued Cash',
                 'Interest accrued this period, not yet posted (negative = owed)'),
    BalanceField('GrossPositionValue', 'Gross Position Value',
                 'Absolute market value of all positions'),
    BalanceField('InitMarginReq', 'Initial Margin Requirement',
                 'Initial margin of the current positions'),
    BalanceField('MaintMarginReq', 'Maintenance Margin Requirement',
                 'Maintenance margin of the current positions'),
    BalanceField('AvailableFunds', 'Available Funds',
                 'Equity with loan value minus initial margin: room to open positions'),
    BalanceField('ExcessLiquidity', 'Excess Liquidity',
                 'Equity with loan value minus maintenance margin: cushion before liquidation'),
    BalanceField('SMA', 'Special Memorandum Account',
                 'Reg-T SMA: overnight margin room'),
    BalanceField('BuyingPower', 'IBKR Buying Power',
                 "IBKR's own figure (up to 4x on margin); the platform sizes on a Reg-T 2x figure instead"),
    BalanceField('EquityWithLoanValue', 'Equity With Loan Value',
                 'Cash plus marginable securities value (option value excluded)'),
    BalanceField('NetLiquidation', 'Net Liquidation',
                 'Total account value if every position were closed now'),
)


# ---------------------------------------------------------------------------
# Value parsing
# ---------------------------------------------------------------------------

def _parse_amount(value: Any) -> Tuple[Optional[float], Optional[str]]:
    """``(amount, problem)`` for one raw value. ``None`` -> not returned; junk -> named."""
    if value is None:
        return None, NOT_RETURNED
    if isinstance(value, bool):
        return None, f'not a number: {value!r}'
    try:
        number = Decimal(str(value).strip())
    except (InvalidOperation, ValueError):
        return None, f'not a number: {value!r}'
    if not number.is_finite():
        return None, f'not a number: {value!r}'
    return float(number), None


def _rows(fields: Sequence[BalanceField], read: Callable[[str], Any]) -> Tuple[BrokerBalanceRow, ...]:
    rows = []
    for field in fields:
        amount, problem = _parse_amount(read(field.raw_field))
        rows.append(BrokerBalanceRow(field.raw_field, field.label, amount, field.meaning, problem))
    return tuple(rows)


def format_usd(amount: float) -> str:
    """``-7389.21`` -> ``'-$7,389.21'``, 2 dp. A value that rounds to zero is ``'$0.00'``,
    never ``'-$0.00'``."""
    rounded = round(amount, 2)
    if rounded == 0:
        return '$0.00'
    return f'-${abs(rounded):,.2f}' if rounded < 0 else f'${rounded:,.2f}'


# ---------------------------------------------------------------------------
# Per-broker mapping (pure)
# ---------------------------------------------------------------------------

def apply_tastytrade_effects(payload: Mapping[str, Any]) -> dict:
    """A copy of the raw balances payload with the effect-signed fields signed.

    ``"Debit"`` -> ``-abs(value)``, as the SDK does; a non-numeric value is left for the
    row parser to report."""
    data = dict(payload)
    for key in TASTYTRADE_EFFECT_SIGNED:
        if data.get(f'{key}-effect') == 'Debit' and data.get(key) is not None:
            try:
                data[key] = -abs(Decimal(str(data[key])))
            except (InvalidOperation, ValueError):
                pass
    return data


def tastytrade_rows(payload: Mapping[str, Any]) -> Tuple[BrokerBalanceRow, ...]:
    """Rows from TastyTrade's raw ``/balances/USD`` payload (dasherized keys)."""
    data = apply_tastytrade_effects(payload)
    rows = _rows(TASTYTRADE_FIELDS, lambda key: data.get(key))
    by_field = {r.raw_field: r for r in rows}
    nlv = by_field['net-liquidating-value'].amount
    cash = by_field['cash-balance'].amount
    if nlv is None or cash is None:
        return rows
    # Holdings is DERIVED (NLV minus total cash), not a broker field, so it goes in the
    # meaning text, never in a row of its own -- and only when both inputs are real.
    meaning = (f'Total account equity: holdings {format_usd(nlv - cash)} '
               f'+ cash {format_usd(cash)}')
    return tuple(
        BrokerBalanceRow(r.raw_field, r.label, r.amount, meaning, r.problem)
        if r.raw_field == 'net-liquidating-value' else r
        for r in rows)


def alpaca_rows(trade_account: Any) -> Tuple[BrokerBalanceRow, ...]:
    """Rows from an alpaca-py ``TradeAccount`` (money fields are ``Optional[str]``)."""
    return _rows(ALPACA_FIELDS, lambda name: getattr(trade_account, name, None))


def ibkr_rows(numbers: Mapping[str, float]) -> Tuple[BrokerBalanceRow, ...]:
    """Rows from the numeric IBKR account tags (``ibkr_mapping.select_account_values``)."""
    return _rows(IBKR_FIELDS, lambda tag: numbers.get(tag))


# ---------------------------------------------------------------------------
# Redaction
# ---------------------------------------------------------------------------

#: Shortest value redacted by exact match; shorter strings ("1", "USD") are not secrets
#: and would shred ordinary text.
_MIN_REDACT_LEN = 4


def sensitive_values(settings: Mapping[str, Any], extra: Iterable[Any] = ()) -> Tuple[str, ...]:
    """The exact strings an error text must not contain: every credential setting
    (``is_secret_setting``), the broker account id setting, plus ``extra`` (the live
    account number)."""
    values = []
    for key, value in settings.items():
        if not isinstance(value, str):
            continue
        if is_secret_setting(key) or key == 'account_id':
            values.append(value)
    values.extend(str(v) for v in extra if v is not None)
    # Longest first, so a value that contains another is replaced whole.
    return tuple(sorted({v.strip() for v in values if len(v.strip()) >= _MIN_REDACT_LEN},
                        key=len, reverse=True))


def redact_error_text(text: str, values: Iterable[str]) -> str:
    """``text`` with each exact ``value`` and every pattern-recognised credential redacted."""
    for value in values:
        text = text.replace(value, REDACTED)
    return redact_text(text)


def sensitive_values_for_account(account_id: int) -> Tuple[str, ...]:
    """``sensitive_values`` from the account's stored settings, read from the DB (read-only).

    Used where no adapter object exists to ask -- the adapter's construction is what failed,
    and its message ("Account <number> not found on TastyTrade.") may carry the number."""
    from sqlmodel import select
    from ...core.db import get_db
    from ...core.models import AccountSetting
    with get_db() as session:
        settings = {row.key: row.value_str for row in session.exec(
            select(AccountSetting).where(AccountSetting.account_id == account_id)).all()}
    return sensitive_values(settings)


# ---------------------------------------------------------------------------
# What the widget calls (in a worker thread)
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class BrokerBalancesResult:
    """One card's content. Exactly one of ``rows`` (non-empty), ``error``, ``unsupported``."""
    account_id: int
    account_name: str
    provider: str
    rows: Tuple[BrokerBalanceRow, ...] = ()
    error: Optional[str] = None
    unsupported: Optional[str] = None


def fetch_broker_balances(account_id: int, account_name: str, provider: str,
                          get_instance: Optional[Callable[[int], Any]] = None) -> BrokerBalancesResult:
    """Read one account's broker balances live. Blocking: run it in ``run.io_bound``.

    Never raises: a failure becomes ``error`` (redacted, logged at ERROR); an adapter
    without ``get_broker_balances`` becomes ``unsupported``. Read-only -- no order, no
    DB write."""
    if get_instance is None:
        from ...core.utils import get_account_instance_from_id as get_instance
    result = dict(account_id=account_id, account_name=account_name, provider=provider)
    try:
        account = get_instance(account_id)
        if account is None:
            raise LookupError(f'account definition {account_id} not found')
        if getattr(type(account), 'get_broker_balances', None) is None:
            return BrokerBalancesResult(
                **result, unsupported=f'{provider} accounts do not publish broker balances '
                                      f'({type(account).__name__} has no get_broker_balances)')
        rows = tuple(account.get_broker_balances())
        if not rows:
            raise BrokerBalancesError(f'{type(account).__name__}.get_broker_balances returned no rows')
        return BrokerBalancesResult(**result, rows=rows)
    except BrokerBalancesError as e:
        # Already redacted and logged by the adapter.
        return BrokerBalancesResult(**result, error=str(e))
    except Exception as e:  # the card must show WHY, whatever went wrong
        try:
            values = sensitive_values_for_account(account_id)
        except Exception as lookup_error:
            # Cannot tell what to redact: say nothing about the original message.
            logger.error(f'[Account {account_id}] broker balances failed ({type(e).__name__}) and '
                         f'the settings needed to redact the reason could not be read '
                         f'({type(lookup_error).__name__})')
            return BrokerBalancesResult(
                **result, error=f'{type(e).__name__} (reason withheld: could not be redacted)')
        text = redact_error_text(f'{type(e).__name__}: {e}', values)
        logger.error(f'[Account {account_id}] broker balances could not be read: {text}')
        return BrokerBalancesResult(**result, error=text)


def raise_redacted(account_id: int, exc: Exception, description: str,
                   values: Iterable[str]) -> None:
    """Log and raise ``BrokerBalancesError`` from an adapter's failed fetch.

    No traceback is logged ON PURPOSE: the original exception's text (an httpx URL, say)
    can carry the account number, which ``values`` redacts here but a formatted
    traceback would print verbatim."""
    text = redact_error_text(description, tuple(values))
    logger.error(f'[Account {account_id}] broker balances could not be read: '
                 f'{type(exc).__name__}: {text}')
    raise BrokerBalancesError(text) from exc
