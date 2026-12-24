"""
Shared test fixtures for BA2 Trade Platform unit tests.

Provides:
- In-memory SQLite test database (patched over production engine)
- MockAccount: concrete AccountInterface with canned broker responses
- MockExpert: concrete MarketExpertInterface with canned analysis results
- Factory-created DB records (account definitions, expert instances, etc.)
"""
import atexit
import logging
import os
import shutil
import tempfile

# --- Real-store isolation (must run BEFORE any ba2 module is imported) ----------------------------
# ``ba2_common.config`` and ``ba2_trade_platform.config`` read DB_FILE / LOG_FOLDER from the environment
# at IMPORT, and their defaults are the DEV instance's own database and log folder. A test that ran the
# real ``wire_all_seams()`` therefore pointed the engine at the dev DB and wrote rows into it (three
# ``acc-fmp`` accounts, found 2026-11-18), and every test's ERROR records landed in the dev error log.
# Both now live in a folder made for this run and removed at exit. ``_refuse_real_db_files`` below is
# the second line: an engine on any file outside a temporary folder fails the test that asked for it.
TEST_HOME = tempfile.mkdtemp(prefix="ba2-root-tests-")
os.environ["DB_FILE"] = os.path.join(TEST_HOME, "db.sqlite")
os.environ["LOG_FOLDER"] = os.path.join(TEST_HOME, "logs")


@atexit.register
def _remove_test_home():
    logging.shutdown()  # the rotating handlers hold the log files open (Windows will not delete them)
    shutil.rmtree(TEST_HOME, ignore_errors=True)


import pytest
from unittest.mock import patch, MagicMock
from sqlmodel import SQLModel, Session, create_engine
from sqlalchemy.pool import StaticPool
from datetime import datetime, timezone

# Import models to register them with SQLModel metadata
from ba2_trade_platform.core.models import (
    AccountDefinition, ExpertInstance, ExpertSetting, AccountSetting,
    ExpertRecommendation, MarketAnalysis, TradingOrder, Transaction,
    Ruleset, EventAction, RulesetEventActionLink, AppSetting,
    TradeActionResult, ActivityLog, Instrument, Position,
    AnalysisOutput, PersistedQueueTask, LLMUsageLog, SmartRiskManagerJob,
    OptionIVSnapshot, OptionActivity,
    PortfolioAllocationConfig, PortfolioAllocationLabel, PortfolioAllocationSymbol,
    PortfolioIncomeEvent, PortfolioAllocationRun,
)
# The in-tree live-only tables, registered before any ``create_all`` exactly as ``main.initialize_system`` and
# ``alembic/env.py`` register them. The services import these modules lazily, so without this the FIRST test of a
# run to reach one (after its schema was already created) failed with "no such table: allocator_exclusion"
# (tests/test_portfolio_allocation_submit.py run alone), and passed whenever an earlier file had imported it.
import ba2_trade_platform.core.allocator_protection_models  # noqa: E402,F401
import ba2_trade_platform.core.growth_snapshot_models  # noqa: E402,F401
import ba2_trade_platform.core.position_split_models  # noqa: E402,F401
from ba2_trade_platform.core.types import (
    OrderStatus, OrderDirection, OrderType, OrderOpenType,
    OrderRecommendation, RiskLevel, TimeHorizon, TransactionStatus,
    ExpertEventRuleType, AnalysisUseCase, MarketAnalysisStatus,
)
from ba2_trade_platform.core.interfaces.AccountInterface import AccountInterface
from ba2_trade_platform.core.interfaces.OptionsAccountInterface import OptionsAccountInterface
from ba2_trade_platform.core.interfaces.MarketExpertInterface import MarketExpertInterface


def _is_temporary_path(path: str) -> bool:
    path = os.path.normcase(os.path.realpath(path))
    for root in (tempfile.gettempdir(), TEST_HOME):
        root = os.path.normcase(os.path.realpath(root))
        try:
            if os.path.commonpath([path, root]) == root:
                return True
        except ValueError:  # another drive
            continue
    return False


def _refuse_real_db_files():
    """Every engine of the package is built by ``ba2_common.core.db._build_engine``: wrap it so a test can
    only open ``:memory:`` or a file under a temporary folder (``tmp_path``, the session folder above)."""
    import ba2_common.core.db as _pkg_db

    build = _pkg_db._build_engine

    def _build_engine_for_tests(db_file):
        if db_file != ":memory:" and not _is_temporary_path(db_file):
            raise RuntimeError(
                f"a test asked for a database engine on {db_file!r}, which is outside a temporary folder. "
                f"Tests never open a real database: use tmp_path, or the in-memory test engine.")
        return build(db_file)

    _pkg_db._build_engine = _build_engine_for_tests


_refuse_real_db_files()


# ---------------------------------------------------------------------------
# Database fixtures
# ---------------------------------------------------------------------------

@pytest.fixture(scope="session")
def test_engine():
    """Create an in-memory SQLite engine shared across the entire test session."""
    # SQLite ``:memory:`` is served by SQLAlchemy's SingletonThreadPool: ONE connection (= one private
    # in-memory database) PER THREAD, and the pool keeps at most ``pool_size`` (default 5) of them,
    # closing arbitrary ones beyond that. A test run that touches the DB from more than five threads
    # (worker queues, schedulers, warm workers) can therefore close the MAIN thread's connection; its
    # next use opens a brand-new EMPTY database and fails with "no such table: expertsetting" /
    # "no such table: tradingorder" -- sporadic, order-dependent, and never in the test's own code.
    # A pool this large is never evicted from within a session.
    engine = create_engine(
        "sqlite:///:memory:",
        connect_args={"check_same_thread": False},
        pool_size=4096,
    )
    SQLModel.metadata.create_all(engine)
    return engine


#: Thread-name fragments of the long-lived managers a test must stop (APScheduler, the trade manager's
#: refresh, the worker queue, the warm service). A thread of this kind still alive after its test is
#: REPORTED (a warning naming the test), so the culprit of a cross-test DB / timing interference is
#: named instead of discovered by bisecting a 30-minute run.
_MANAGER_THREAD_MARKERS = ("APScheduler", "TradeManager", "WorkerQueue", "worker_queue", "warm",
                           "JobManager", "account-refresh", "dgs3mo")


@pytest.fixture(autouse=True)
def _report_leaked_manager_threads(request):
    import threading
    import warnings
    before = {t.ident for t in threading.enumerate()}
    yield
    leaked = [t.name for t in threading.enumerate()
              if t.ident not in before and t.is_alive()
              and any(m.lower() in t.name.lower() for m in _MANAGER_THREAD_MARKERS)]
    if leaked:
        warnings.warn(f"{request.node.nodeid} left manager thread(s) running: {sorted(set(leaked))}",
                      RuntimeWarning, stacklevel=1)


@pytest.fixture(autouse=True)
def reset_test_db(test_engine):
    """Reset the shared in-memory DB to empty tables before EVERY test.

    The engine is session-scoped for speed, but most tests write through the
    production db helpers (add_instance/update_instance) which commit to the
    shared DB with no rollback. Without this reset, rows accumulate across tests
    and leak between them — invisible in the fixed pytest collection order, but
    a source of order-dependent failures once pytest-randomly shuffles tests.
    Dropping + recreating the schema gives each test a clean database.
    """
    SQLModel.metadata.drop_all(test_engine)
    SQLModel.metadata.create_all(test_engine)
    yield


@pytest.fixture(autouse=True)
def reset_account_filter_state():
    """Reset the UI account-filter module globals, which outlive the database.

    ``reset_test_db`` gives every test an empty schema, but
    ``ui/account_filter_context.py`` keeps three things in PROCESS globals that no
    fixture touched: the selected account id (``_last_known_account_id``, the
    mirror threaded callers read), the 60-second accounts listing cache and the
    per-account expert-id cache. So a module that selected account 2 left that id
    behind for the next module, whose fresh database has no account 2 — and ids
    are handed out from 1 again, so a leaked cache entry can even be answered by a
    DIFFERENT account with the same id. Stale-by-construction state, not a
    property of any test.

    Only resets a module that is ALREADY imported: if nothing pulled it in there
    is nothing to leak, and importing it here would put nicegui in the import path
    of every non-UI test run.
    """
    import sys
    afc = sys.modules.get('ba2_trade_platform.ui.account_filter_context')
    if afc is not None:
        afc._last_known_account_id = None
        afc._accounts_cache['data'] = None
        afc._accounts_cache['timestamp'] = 0
        afc._expert_ids_cache['data'] = {}
        afc._expert_ids_cache['timestamp'] = 0
    yield


@pytest.fixture(autouse=True)
def forget_nicegui_test_clients():
    """Drop the ``nicegui.Client`` objects a test constructed, so they cannot starve other tests.

    NiceGUI answers ``ui.context.client`` outside any ``with`` block by lazily creating a pseudo
    "script" client -- but ONLY while ``Client.instances`` is empty. A test that builds its own
    ``Client(page(...), request=None)`` registers it there and (its fixture removes the elements,
    not the registry entry) leaves it behind, after which every later test that touches
    ``ui.context.client`` bare -- ``tests/test_batch_import_upload.py`` is one -- dies with "The
    current slot cannot be determined because the slot stack for this task is empty". It only
    showed once a client-building test file sorted BEFORE that one in pytest's alphabetical order.
    The script client NiceGUI itself created is never touched.
    """
    import sys
    client_module = sys.modules.get('nicegui.client')
    before = set(client_module.Client.instances) if client_module is not None else set()
    yield
    client_module = sys.modules.get('nicegui.client')
    if client_module is None:
        return
    core_module = sys.modules.get('nicegui.core')
    script_client = getattr(core_module, 'script_client', None)
    for client_id in set(client_module.Client.instances) - before:
        if client_module.Client.instances[client_id] is not script_client:
            client_module.Client.instances.pop(client_id, None)


@pytest.fixture(autouse=True)
def close_ibkr_runtimes():
    """IBKRAccount keeps one connection runtime (a daemon loop thread) per account id in a
    process-wide registry; account ids restart at 1 in every test. Close whatever a test left."""
    yield
    import sys
    runtime = sys.modules.get("ba2_trade_platform.modules.accounts.ibkr_runtime")
    if runtime is not None:
        runtime.shutdown_all_runtimes()


# ---------------------------------------------------------------------------
# Phase 6 seam wiring (done at conftest import time, BEFORE any test module is
# collected). The shimmed in-tree experts/interfaces now execute the *package*
# code, which resolves expert/account instances via
# ``ba2_common.core.instance_resolver.get_instance_resolver()`` and routes
# TradeConditions provider lookups via ``set_provider_resolver``. Production wires
# these in ``core/seam_wiring.wire_all_seams()`` at startup; the test process must
# do the equivalent so package code does not raise *NotConfigured.
#
# This runs at MODULE IMPORT (not in a fixture) on purpose: some test modules
# replace ``sys.modules['ba2_trade_platform']`` with a MagicMock at collection
# time (direct-file-load tests). Wiring here, before collection, captures the real
# get_provider/resolver while the package is still intact. The DB seam is handled
# per-test by ``patch_db_engine``. The LLM-service seam is intentionally NOT wired
# (it would import the heavy langchain ModelFactory; LLM-touching tests mock it).
# ---------------------------------------------------------------------------
def _wire_package_seams_for_tests():
    from ba2_common.core.instance_resolver import set_instance_resolver
    from ba2_trade_platform.core.instance_registry import LiveInstanceResolver
    set_instance_resolver(LiveInstanceResolver())

    from ba2_common.core import TradeConditions
    from ba2_trade_platform.modules import dataproviders as _dp
    # Use a dynamic resolver that looks up dataproviders.get_provider on each call,
    # so tests that ``monkeypatch.setattr(dataproviders, "get_provider", ...)`` to
    # inject a fake provider still take effect (the package TradeConditions holds
    # the resolver, not the module attribute). Production wires get_provider
    # directly; behaviour is identical for the unpatched case.
    TradeConditions.set_provider_resolver(
        lambda category, name, **kw: _dp.get_provider(category, name, **kw)
    )


_wire_package_seams_for_tests()


@pytest.fixture(autouse=True)
def history_source_seams_unwired():
    """The per-account history-source seams (wire_all_seams step 4b) resolve an expert's ACCOUNT in the DB; most tests use stub
    experts / ``MockAccount`` rows that no real resolver can classify. Every test starts with them unwired (the pre-feature
    behaviour); the tests of the feature wire them explicitly.

    That includes the rule conditions' history seam (``TradeConditions.set_account_history_provider_resolver``,
    152a33b6, wired by step 4): several tests run the REAL ``wire_all_seams()`` (boot smoke, seam wiring, phase-6
    golden, market-condition live context) and restore only the seams they knew about, which left every later rule
    condition resolving a ``MockAccount`` row through ``account_history`` ("unknown provider 'MockAccount'")."""
    from ba2_common.core import TradeConditions as tc_module
    from ba2_common.core import TradeRiskManagement as rm_module
    from ba2_common.core import backtest_context as bc
    before = (bc.get_live_history_resolver(), rm_module.get_indicator_provider_resolver(),
              tc_module.get_account_history_provider_resolver())
    bc.set_live_history_resolver(None)
    rm_module.set_indicator_provider_resolver(None)
    tc_module.set_account_history_provider_resolver(None)
    yield
    bc.set_live_history_resolver(before[0])
    rm_module.set_indicator_provider_resolver(before[1])
    tc_module.set_account_history_provider_resolver(before[2])


@pytest.fixture(autouse=True)
def patch_db_engine(test_engine):
    """Point the DB engine at the in-memory test DB so all code uses it.

    Phase 6: the DB implementation now lives in the package (ba2_common.core.db),
    which serves every helper (add_instance/get_db/...) from its own lazily-built
    ``get_engine()`` (memoized in ``ba2_common.core.db._engine``). The in-tree
    ``ba2_trade_platform.core.db`` is a re-export shim and no longer owns a real
    ``engine`` global. So we seed the PACKAGE engine with the test engine for the
    duration of each test (restoring the previous value afterwards), which is what
    the package helpers actually consult.
    """
    import ba2_common.core.db as _pkg_db
    _saved = _pkg_db._engine
    _pkg_db._engine = test_engine
    try:
        yield
    finally:
        _pkg_db._engine = _saved


@pytest.fixture(autouse=True)
def no_prompt_replacement_threads(monkeypatch):
    """A replaced stop starts a watcher thread that talks to the DB; tests drive ``prompt_replacement.run`` directly."""
    from ba2_trade_platform.core import prompt_replacement
    monkeypatch.setattr(prompt_replacement, "ENABLED", False)


@pytest.fixture(autouse=True)
def join_stored_copy_refresh_threads(patch_db_engine):
    """Two background daemon threads write stored copies to the DB: the dividend forecast's refresh of stale FMP
    histories (``services.growth_snapshot``) and the allocator page's dividends top-up (``services.portfolio``).
    Wait for them BEFORE the engine is restored: a daemon thread doing DB work past its test's teardown once raced
    the fixture into a Windows access violation, and one that calls ``get_engine()`` in the gap between two tests
    can install an engine without tables under the next test."""
    yield
    import sys
    snapshots = sys.modules.get("ba2_trade_platform.services.growth_snapshot")
    if snapshots is not None:
        snapshots.join_dividend_history_refresh(timeout=30)
    portfolio = sys.modules.get("ba2_trade_platform.services.portfolio")
    if portfolio is not None:
        portfolio.join_dividends_refresh(timeout=30)
    # The same race, from the package's async ActivityLog writer (``ba2_common.core.db.log_activity`` queues, the
    # "ActivityLogWorker" daemon writes): an entry queued at the end of a test (a close-order activity, say) was
    # written in the gap, the worker's ``get_engine()`` found no engine and built one on the session's empty
    # db.sqlite, and that engine replaced the in-memory test engine under the NEXT test ("no such table:
    # accountdefinition" at that test's first insert; order-dependent, e.g. test_breached_stop_force_close.py
    # alone). Drain and stop it here; the next ``log_activity`` starts a fresh worker.
    import ba2_common.core.db as _pkg_db
    _pkg_db._stop_activity_log_worker()


@pytest.fixture
def db_session(test_engine):
    """Provide a fresh session per test with automatic cleanup."""
    connection = test_engine.connect()
    transaction = connection.begin()
    session = Session(bind=connection)
    yield session
    session.close()
    transaction.rollback()
    connection.close()


# ---------------------------------------------------------------------------
# MockAccount — concrete AccountInterface for tests
# ---------------------------------------------------------------------------

class MockAccount(AccountInterface, OptionsAccountInterface):
    """Test double for AccountInterface with configurable canned responses."""

    def __init__(self, id_or_definition):
        """Initialize with an ID. Bypasses parent __init__ to avoid DB lookups."""
        if isinstance(id_or_definition, int):
            self.id = id_or_definition
        else:
            self.id = id_or_definition
        self._settings_cache = None
        # Instance-level state to avoid cross-test leaks
        self._prices = {"AAPL": 150.0, "MSFT": 400.0, "GOOGL": 170.0}
        self._balance = 100_000.0
        self._positions = []
        self._submit_order_result = True
        self._option_positions = []          # list[OptionPosition]
        self._submitted_option_orders = []   # capture for assertions
        self._atm_iv = {"AAPL": 0.30, "MSFT": 0.28, "GOOGL": 0.33}
        # Initialize price cache for this account
        with self._CACHE_LOCK:
            if self.id not in self._GLOBAL_PRICE_CACHE:
                self._GLOBAL_PRICE_CACHE[self.id] = {}

    @classmethod
    def get_settings_definitions(cls):
        return {}

    def decision_label(self):
        # The option DTE label (OptionsAccountInterface.decision_label, read by option entries
        # and the DTE exit conditions): pinned to ``date.today()``, the date these tests build
        # expiries from, rather than the interface's New York-date default -- which differs
        # from the machine's local date for part of every day and would move DTE by one.
        from datetime import date
        return date.today()

    def get_balance(self):
        return self._balance

    def get_account_info(self):
        # ``cash`` completed for OPT-L5. The mock's single ``_balance`` IS its cash — it
        # holds no marked-to-market stock — and the option delivery gate reads
        # ``AccountSnapshot.cash`` (built from this dict by
        # ``ReadOnlyAccountInterface.get_account_snapshot``) precisely so it can no longer
        # be handed total equity. Omitting the key made cash UNMEASURABLE, which the gate
        # correctly refuses on; the fixture was incomplete, not the guard.
        return {"balance": self._balance, "cash": self._balance, "equity": self._balance}

    def get_positions(self):
        return self._positions

    def get_orders(self, status=None):
        return []

    def get_instrument_current_price(self, symbol, price_type=None):
        return self._prices.get(symbol)

    def submit_order(self, order, is_closing_order=False):
        if not self._submit_order_result:
            return None
        order.status = OrderStatus.FILLED
        order.filled_qty = order.quantity
        order.open_price = self._prices.get(order.symbol, 100.0)
        return order

    def cancel_order(self, order):
        order.status = OrderStatus.CANCELED
        return order

    def refresh_account(self):
        pass

    def refresh_orders(self):
        pass

    def refresh_positions(self):
        pass

    def get_order_by_broker_id(self, broker_order_id):
        return None

    def symbols_exist(self, symbols):
        return {s: True for s in symbols}

    def _submit_order_impl(self, trading_order, tp_price=None, sl_price=None, is_closing_order=False, use_complex_order=False):
        if not self._submit_order_result:
            return None
        trading_order.status = OrderStatus.FILLED
        trading_order.filled_qty = trading_order.quantity
        trading_order.open_price = self._prices.get(trading_order.symbol, 100.0)
        return trading_order

    def _get_instrument_current_price_impl(self, symbol_or_symbols, price_type='bid'):
        if isinstance(symbol_or_symbols, list):
            return {s: self._prices.get(s) for s in symbol_or_symbols}
        return self._prices.get(symbol_or_symbols)

    def get_order(self, order_id):
        return None

    def modify_order(self, order_id):
        return None

    def _set_order_tp_impl(self, trading_order, tp_price):
        return True

    def _set_order_sl_impl(self, trading_order, sl_price):
        return True

    def _set_order_tp_sl_impl(self, trading_order, tp_price, sl_price):
        return True

    def adjust_tp(self, transaction, new_tp_price, source=""):
        return True

    def adjust_sl(self, transaction, new_sl_price, source=""):
        return True

    def adjust_tp_sl(self, transaction, new_tp_price=None, new_sl_price=None, source=""):
        return True

    def get_dividends(self, symbol=None, start_date=None, end_date=None):
        return []

    def get_filled_trades(self, symbol=None, start_date=None, end_date=None):
        return []

    def get_balance_history(self, start_date=None, end_date=None):
        return []

    # --- OptionsAccountInterface (canned doubles) ---
    def _mk_contract(self, underlying, right, strike, expiry):
        from ba2_trade_platform.core.option_types import OptionContract
        spot = self._prices.get(underlying, 100.0)
        intrinsic = max(0.0, (spot - strike) if right.value == "call" else (strike - spot))
        mid = round(intrinsic + 2.0, 2)
        occ = f"{underlying}{expiry:%y%m%d}{'C' if right.value == 'call' else 'P'}{int(strike * 1000):08d}"
        return OptionContract(
            symbol=occ, underlying=underlying, option_type=right, strike=strike, expiry=expiry,
            bid=mid - 0.1, ask=mid + 0.1, last=mid, implied_volatility=0.30,
            delta=0.5, gamma=0.02, theta=-0.03, vega=0.1, open_interest=1000, volume=250)

    def get_option_chain(self, underlying, expiry_min, expiry_max, option_type=None,
                         strike_min=None, strike_max=None):
        from ba2_trade_platform.core.types import OptionRight
        # NOTE: expiry window not modeled; every contract uses expiry_max.
        expiry = expiry_max
        spot = self._prices.get(underlying, 100.0)
        rights = [option_type] if option_type else [OptionRight.CALL, OptionRight.PUT]
        out = []
        for r in rights:
            for k in (round(spot * 0.95), round(spot), round(spot * 1.05)):
                if strike_min is not None and k < strike_min:
                    continue
                if strike_max is not None and k > strike_max:
                    continue
                out.append(self._mk_contract(underlying, r, float(k), expiry))
        return out

    def get_option_quote(self, contract_symbol):
        from ba2_trade_platform.core.option_types import OptionQuote
        # NOTE: canned quote; intentionally not derived from _mk_contract pricing.
        return OptionQuote(symbol=contract_symbol, bid=2.0, ask=2.2, last=2.1,
                           implied_volatility=0.30, delta=0.5, gamma=0.02, theta=-0.03, vega=0.1)

    def get_atm_implied_volatility(self, underlying):
        return self._atm_iv.get(underlying, 0.30)

    def get_option_positions(self):
        return self._option_positions

    def _submit_option_order_impl(self, trading_order, legs, leg_orders=None):
        from ba2_trade_platform.core.types import OrderStatus
        from ba2_trade_platform.core.db import update_instance
        trading_order.status = OrderStatus.FILLED
        trading_order.filled_qty = trading_order.quantity
        trading_order.broker_order_id = f"mock-opt-{trading_order.id}"
        update_instance(trading_order)
        if leg_orders:
            for i, lo in enumerate(leg_orders):
                lo.status = OrderStatus.FILLED
                lo.filled_qty = lo.quantity
                lo.broker_order_id = f"mock-opt-{trading_order.id}-leg{i}"
                update_instance(lo)
        self._submitted_option_orders.append(trading_order)
        return trading_order

    def close_option_position(self, position, order_type="limit", limit_price=None,
                              transaction_id=None):
        # RIDES the open position's transaction, like the live and backtest adapters.
        # This double previously mirrored the pre-OPT-S5 live shape (transaction_id omitted),
        # so it minted a fresh Transaction per close and could never have exposed the defect.
        from ba2_trade_platform.core.option_types import OptionLeg
        from ba2_trade_platform.core.types import OrderDirection
        close_side = OrderDirection.SELL if position.side == OrderDirection.BUY else OrderDirection.BUY
        intent = "sell_to_close" if position.side == OrderDirection.BUY else "buy_to_close"
        leg = OptionLeg(contract_symbol=position.contract_symbol, side=close_side,
                        position_intent=intent, option_type=position.option_type,
                        strike=position.strike, expiry=position.expiry, underlying=position.underlying)
        if transaction_id is None:
            transaction_id = self.open_option_transaction_id_for_contract(
                position.contract_symbol)
        return self.submit_option_order([leg], int(position.quantity), order_type, limit_price,
                                        option_strategy="close", transaction_id=transaction_id)


# ---------------------------------------------------------------------------
# MockExpert — concrete MarketExpertInterface for tests
# ---------------------------------------------------------------------------

class MockExpert(MarketExpertInterface):
    """Test double for MarketExpertInterface with canned analysis results."""

    def __init__(self, id_val):
        """Initialize with an ID. Bypasses parent __init__ to avoid DB lookups."""
        self.id = id_val
        self._settings_cache = None

    @classmethod
    def get_settings_definitions(cls):
        return {
            "test_setting": {
                "type": "str",
                "required": False,
                "default": "test_value",
                "description": "A test setting",
            },
            "test_int_setting": {
                "type": "int",
                "required": False,
                "default": 24,
                "description": "A test integer setting",
            }
        }

    @classmethod
    def description(cls):
        return "Mock expert for testing"

    def run_analysis(self, symbol, market_analysis):
        return ExpertRecommendation(
            instance_id=self.id,
            market_analysis_id=market_analysis.id if market_analysis else None,
            symbol=symbol,
            recommended_action=OrderRecommendation.BUY,
            expected_profit_percent=5.0,
            price_at_date=150.0,
            details="Mock analysis result",
            confidence=75.0,
            risk_level=RiskLevel.MEDIUM,
            time_horizon=TimeHorizon.SHORT_TERM,
        )

    def get_enabled_instruments(self):
        return ["AAPL", "MSFT"]

    def render_market_analysis(self, market_analysis):
        return "Mock market analysis"


# ---------------------------------------------------------------------------
# Convenience fixtures for common test objects
# ---------------------------------------------------------------------------

@pytest.fixture
def mock_account_def():
    """Create and persist an AccountDefinition, return it with its ID."""
    from tests.factories import create_account_definition
    return create_account_definition()


@pytest.fixture
def mock_account(mock_account_def):
    """Return a MockAccount instance backed by a real DB record."""
    return MockAccount(mock_account_def.id)


@pytest.fixture
def mock_expert_instance(mock_account_def):
    """Create and persist an ExpertInstance, return it."""
    from tests.factories import create_expert_instance
    return create_expert_instance(account_id=mock_account_def.id, expert="MockExpert")


@pytest.fixture
def mock_expert(mock_expert_instance):
    """Return a MockExpert instance backed by a real DB record."""
    return MockExpert(mock_expert_instance.id)


@pytest.fixture
def sample_recommendation(mock_expert_instance):
    """Create and persist a sample ExpertRecommendation."""
    from tests.factories import create_recommendation
    return create_recommendation(instance_id=mock_expert_instance.id)


@pytest.fixture(autouse=True)
def _test_fakes_declare_a_greeks_source(monkeypatch):
    """Options-account fakes here declare one greeks source, once (see the same fixture in
    packages/common/tests/conftest.py). Building an option entry record on an account with no
    ``OPTION_GREEKS_SOURCE`` raises; production classes declare their own and are unaffected."""
    from ba2_common.core.interfaces.OptionsAccountInterface import (
        OptionsAccountInterface as _OAI)
    monkeypatch.setattr(_OAI, "OPTION_GREEKS_SOURCE", "test_fake")


@pytest.fixture(autouse=True)
def _buying_power_failure_memory_starts_empty():
    """The buying-power read remembers a failed read per ACCOUNT ID for a few seconds
    (``MarketExpertInterface._BP_FAILED_READS``); fake accounts here reuse small ids, so a failure
    pinned by one test must never leak into the next."""
    from ba2_common.core.interfaces.MarketExpertInterface import MarketExpertInterface
    MarketExpertInterface._BP_FAILED_READS.clear()
    yield
    MarketExpertInterface._BP_FAILED_READS.clear()


@pytest.fixture
def _mock_expert_is_resolvable(monkeypatch):
    """An option entry now reads its expert's capital (``get_available_equity_balance_detail``)
    through the instance resolver, so an ``ExpertInstance`` row named ``MockExpert`` must resolve to
    the ``MockExpert`` double here (the production registry knows only real expert classes)."""
    import ba2_trade_platform.core.utils as _utils
    real = _utils.get_expert_class
    monkeypatch.setattr(_utils, "get_expert_class",
                        lambda name: MockExpert if name == "MockExpert" else real(name))
    real_account = _utils.get_account_class
    monkeypatch.setattr(_utils, "get_account_class",
                        lambda name: MockAccount if name == "MockAccount" else real_account(name))


@pytest.fixture(autouse=True)
def api_threadsafe_db(request, patch_db_engine, monkeypatch):
    """Management-API tests only (``pytestmark = pytest.mark.api_db``): serve the DB from ONE shared
    connection. ``test_engine`` is a per-thread ``:memory:`` pool, and a ``TestClient`` request runs in another
    thread than the test, so it would see an empty database ("no such table: appsetting")."""
    if request.node.get_closest_marker("api_db") is None:
        yield
        return
    import ba2_common.core.db as _pkg_db
    from sqlalchemy.pool import StaticPool
    # the API's short-lived broker-read caches key on small account ids that every test reuses
    from ba2_trade_platform.services import _positions_cache
    _positions_cache.clear()
    # log_activity hands the row to a background writer thread that outlives the test; letting it write to (or
    # worse, race the teardown of) the per-test shared engine segfaulted sqlite on Windows. Audit tests assert on
    # the call itself, so a no-op default here loses nothing.
    monkeypatch.setattr("ba2_trade_platform.api.audit.log_activity", lambda *a, **k: None)
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    SQLModel.metadata.create_all(engine)
    saved = _pkg_db._engine
    _pkg_db._engine = engine
    try:
        yield
    finally:
        _pkg_db._engine = saved      # no dispose(): a straggler thread may still hold the connection

@pytest.fixture(autouse=True)
def _fresh_fmp_state():
    """The shared FMP pauses and the dead-endpoint ledger are process-wide (that is their point): one test's
    must not make the next one wait. By attribute, on the live module: a test reloads it."""
    import ba2_providers.fmp_common as fc
    fc._GATE_UNTIL = fc._ERROR_GATE_UNTIL = 0.0
    fc._FAIL_FAST_LEDGER.clear()
    yield
